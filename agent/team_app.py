"""团队协作系统：注册、登录、待办分发、反馈、改动记录。

与归档只读服务分开跑（不同端口），互不影响。

权限模型：
- admin：看所有人待办、审批注册、看所有反馈与改动记录
- developer / operations / data：只看自己岗位的待办、自己的反馈、自己的改动记录
"""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .config import Settings
from .team_store import ROLE_LABELS, Store

# 员工网盘凭据的内存会话：{user_id: {username, password, display_name, expires}}
# 只存内存、30 分钟过期、执行器领取即焚、永不落盘。
_netdisk_sessions: dict[int, dict[str, Any]] = {}

# 前端静态资源版本：内容指纹。
# 2026-11-06 用户要求「改完前端不要再人工 Ctrl+F5」：
# 已打开的页面定时比对这个指纹，变了就自动整页重载；新页面加载时给
# team.js / team.css 带上 ?v= 指纹，浏览器不会再命中旧缓存。
# 缓存键用 (mtime_ns, size)，避免每 10 秒都把文件读一遍；单纯 touch 不改内容时
# 重算出的 md5 相同，不会误触发重载。
_asset_ver_cache: dict[str, tuple[tuple[int, int], str]] = {}


def asset_version(frontend: Path) -> str:
    """login.html / app.html / team.js / team.css 的内容指纹，内容变了才变。"""
    parts: list[str] = []
    for name in ("login.html", "app.html", "team.js", "team.css"):
        path = frontend / name
        try:
            st = path.stat()
            key = (st.st_mtime_ns, st.st_size)
            cached = _asset_ver_cache.get(name)
            if cached and cached[0] == key:
                digest = cached[1]
            else:
                digest = hashlib.md5(path.read_bytes()).hexdigest()[:12]
                _asset_ver_cache[name] = (key, digest)
            parts.append(name + ":" + digest)
        except OSError:
            parts.append(name + ":missing")
    return hashlib.md5("|".join(parts).encode("utf-8")).hexdigest()[:12]


def _require_worker(handler: BaseHTTPRequestHandler) -> bool:
    """执行器认证：X-Worker-Token 必须与服务端 WORKER_TOKEN 一致。"""
    import hmac as _hmac

    expected = os.environ.get("WORKER_TOKEN") or ""
    supplied = handler.headers.get("X-Worker-Token") or ""
    if not expected:
        handler._send_json({"ok": False, "error": "服务端未配置 WORKER_TOKEN"}, 503)
        return False
    if not _hmac.compare_digest(supplied, expected):
        handler._send_json({"ok": False, "error": "worker token 不对"}, 401)
        return False
    return True


def _kdocs_config_path(settings: Any) -> Path:
    """金山应用凭证路径。Settings 上的属性名是 data_home（早期代码写成 agent_home，
    属性不存在又被 except 吞掉，导致配了凭证也永远显示「复制模式」，这里统一）。"""
    return settings.data_home / "config" / "kdocs_app.json"


def _has_kdocs_app(settings: Any) -> bool:
    """有没有配金山企业应用凭证（决定「写入」是真写还是只能复制）。"""
    try:
        from .kdocs_api import load_config

        return bool(load_config(_kdocs_config_path(settings)))
    except Exception:
        return False


def _next_free_row(client: Any, file_id: str, sheet_id: int) -> int:
    """找到某张表最后一个有内容的行的下一行（0-based），保证只追加、不覆盖已有行。"""
    from .kdocs_api import KdocsError

    try:
        sheets = client.sheets(file_id)
    except Exception:
        sheets = []
    for sheet in sheets:
        sid = sheet.get("sheet_id") or sheet.get("sheetId") or sheet.get("id")
        if sid is None:
            continue
        try:
            if int(sid) != int(sheet_id):
                continue
        except (TypeError, ValueError):
            continue
        last = (sheet.get("row_to") or sheet.get("rowTo")
                or sheet.get("max_row") or sheet.get("maxRow"))
        if last is not None:
            return int(last) + 1
    raise KdocsError(
        "拿不到该表的最后一行（file_id=%s sheet_id=%s），请在 config/kdocs_app.json "
        "里给这张表配 start_row" % (file_id, sheet_id))


def _normalize_contacts(items: list[dict[str, Any]], settings: Any) -> list[dict[str, Any]]:
    """把私聊联系人规范化：规范姓名 + 岗位，剔掉自己和噪音。

    库里 from_user 有大小写不一（member5dd52/Member5dd52）、有群成员 ID（wm21PFCAAA…）、
    还有空串，直接丢给前端下拉框会很难看。这里统一按名单对齐一次。
    """
    import json as _json

    roster: dict[str, tuple[str, str]] = {}
    me = ""
    try:
        data = _json.loads(settings.participants_path.read_text(encoding="utf-8"))
        me = str((data.get("current_user") or {}).get("name") or "")
        for key, role_label in (
            ("developers", "开发"),
            ("operations", "运营"),
            ("suppliers", "供应商"),
        ):
            for person in data.get(key) or []:
                label = str(person.get("name") or person.get("id") or "")
                for alias in [person.get("id")] + list(person.get("aliases") or []) + [label]:
                    if alias:
                        roster[str(alias).strip().lower()] = (label or str(alias), role_label)
    except Exception:
        pass

    out: list[dict[str, Any]] = []
    for item in items:
        raw = str(item.get("name") or "").strip()
        if not raw or raw == me:
            continue
        # 群成员 ID（wm21PFCAAA…）不是人名，跳过
        if raw.lower().startswith("wm21pf"):
            continue
        hit = roster.get(raw.lower())
        if hit:
            name, role = hit
        else:
            name, role = raw, ""
        out.append({
            "name": name,
            "raw": raw,          # 查询用原始值，别用规范化后的名字去匹配
            "role": role,
            "count": item.get("count") or 0,
            "last": item.get("last") or 0,
        })
    out.sort(key=lambda x: (-(x["count"] or 0), x["name"]))
    return out


def _self_name(settings: Any) -> str:
    """当前登录企微账号的名字（Memberdcc74），用来把「自己」从联系人里剔掉。"""
    try:
        import json as _json

        data = _json.loads(settings.participants_path.read_text(encoding="utf-8"))
        return str((data.get("current_user") or {}).get("name") or "")
    except Exception:
        return ""


def _json_body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length") or 0)
    if not length:
        return {}
    try:
        return json.loads(handler.rfile.read(length) or b"{}")
    except ValueError:
        return {}


# 追问生成缓存：{batch_id: (时间戳, 追问行)}。模块级，跨请求共享（handler 每请求一个实例）。
ASK_CACHE: dict[str, tuple[float, list[str]]] = {}


def _read_entry_smart(file_path: Path, entry: str) -> bytes:
    """从压缩包读某个条目；一层找不到就进「压缩包里的压缩包」找。

    为什么需要：前端点嵌套包里的图片时，传的 entry 是内层相对路径
    （如「G1 1920×1080/Slice 15.png」），外层 zip 直接 zf.read 会报
    "There is no item named ... in the archive"。
    """
    import io as _io

    from . import archive_preview

    try:
        return archive_preview.read_entry(file_path, entry)
    except Exception as first_exc:  # noqa: BLE001
        # 遍历外层包内的压缩包，逐个试
        try:
            outer_entries = archive_preview.list_entries(file_path)
        except Exception:
            raise first_exc
        for item in outer_entries:
            name = str(item.get("name") or "")
            if not name.lower().endswith((".zip", ".tar", ".gz", ".7z", ".rar")):
                continue
            try:
                nested_bytes = archive_preview.read_entry(file_path, name)
                src = _io.BytesIO(nested_bytes)
                src.name = name
                return archive_preview.read_entry(src, entry)
            except Exception:
                continue
        raise first_exc


def _cookie_token(handler: BaseHTTPRequestHandler) -> str:
    raw = handler.headers.get("Cookie") or ""
    for part in raw.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "team_token":
            return value
    return ""


# 供应商追问标准话术库（原文由数据组 2026-11-11 逐字确认，**文字不改**）。
# 第 1~10 条是数据组原话术；第 11、12 条补上系统规则会查、但原话术没覆盖的库存和重量。
# 用法：按该批次**实际缺口**筛出命中的条目输出，不缺的不问（2026-11-12 用户要求）。
ASK_HEAD = "你好，请确认以下问题："
# (触发关键词, 话术原文)；关键词命中批次未完成待办的标题即输出该条
ASK_CATALOG: tuple[tuple[tuple[str, ...], str], ...] = (
    (("包装",), "请问发货产品包装是否为中文包装或是否含中文？"),
    (("图片", "像素", "白底"), "麻烦提供像素1000以上，比例为1比1的产品图（含尺寸图、白底图）呢？"),
    (("ddp", "DDP", "价格", "费用"), "ddp是否已经把所有费用全部算上并且固定吗？请说明销售平台有哪些限制"),
    (("物流", "自提", "发货方式"), "自提是否可以指定发UPS和FedEx？请确认是否支持指定物流渠道?"),
    (("一件代发", "运费"), "一件代发价格能否提供运费参考表或者预估运费价格呢？"),
    (("颜色",), "麻烦确认表格内产品的颜色是否正确"),
    (("尺寸",), "麻烦确认表格内产品的尺寸是否正确"),
    (("平台", "国家", "区域"), "请问有特定不能上某个平台吗？"),
    (("链接",), "能否提供产品链接呢？"),
    (("说明书",), "缺少说明书能否提供呢？"),
    (("库存", "补货"), "麻烦提供最新的库存数量、库存日期，以及是否有补货计划（无补货请明确说明）？"),
    (("净重", "毛重", "重量"), "麻烦提供产品的净重和毛重（含包装重量）？"),
    (("SKU 清单", "SKU清单"), "麻烦提供本批次具体要上架的 SKU 型号清单（含颜色/规格）？"),
    (("模版", "模板", "上架信息"), "麻烦按下发的上架信息模版填写（有产品类型的必须填），填好发回群里？"),
    (("面单", "PO", "追踪号"), "麻烦确认：能否打面单一件代发、面单上是否显示 PO 号、1 天内能否给到追踪号？"),
)


def build_supplier_ask(gap_titles: list[str]) -> str:
    """按该批次实际缺口，从标准话术库里筛出要问的条目。

    缺口来源：本批次 role=data 且未完成的待办标题（库存/重量/尺寸/链接…）。
    全部不缺 → 返回空串，调用方据此提示「资料已齐」。
    """
    titles = " ".join(str(x or "") for x in gap_titles)
    picked: list[str] = []
    for keys, line in ASK_CATALOG:
        if any(k in titles for k in keys):
            picked.append(line)
    if not picked:
        return ""
    numbered = "\n".join(f"{i}. {line}" for i, line in enumerate(picked, 1))
    return f"{ASK_HEAD}\n{numbered}"


class TeamHandler(BaseHTTPRequestHandler):
    store: Store
    frontend: Path
    settings: Any
    server_version = "TeamApp/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ---------- helpers ----------

    def _send_json(self, payload: Any, status: int = 200, cookie: str | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie is not None:
            self.send_header("Set-Cookie", f"team_token={cookie}; Path=/; HttpOnly; SameSite=Lax")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str) -> None:
        if not path.exists():
            self.send_error(404, "not found")
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_html_with_version(self, path: Path) -> None:
        """HTML 响应：给 team.js / team.css 的 URL 带上内容指纹。

        浏览器即使忽略 no-store，URL 变了也会重新拉文件，页面刷新后必定是新版。
        """
        if not path.exists():
            self.send_error(404, "not found")
            return
        ver = asset_version(self.frontend)
        html = path.read_text(encoding="utf-8")
        html = html.replace('src="/team.js"', 'src="/team.js?v=' + ver + '"')
        html = html.replace('href="/team.css"', 'href="/team.css?v=' + ver + '"')
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _current(self) -> dict[str, Any] | None:
        return self.store.user_by_token(_cookie_token(self))

    def _require(self, role: str | None = None) -> dict[str, Any] | None:
        user = self._current()
        if not user:
            self._send_json({"ok": False, "error": "请先登录"}, 401)
            return None
        if role and user["role"] != role:
            # 管理员可访问所有；普通岗位只能访问自己的
            if not (role == "self" or user["role"] == "admin"):
                self._send_json({"ok": False, "error": "无权访问"}, 403)
                return None
        return user

    def _stock_gate(self, batch_id: str) -> bool:
        """Return True after rejecting downstream work on a zero-stock batch."""
        if not batch_id or not self.store.zero_stock_blocked(batch_id):
            return False
        self._send_json({"ok": False, "error": "该批次零库存，需运营确认有补货计划后才能整理。"}, 409)
        return True

    def _stock_todo_gate(self, todo_id: int) -> bool:
        todo = self.store.todo_by_id(todo_id)
        if not todo:
            return False
        if str(todo.get("source") or "").startswith("zero_stock:"):
            self._send_json({"ok": False, "error": "请在「补货确认」查看或处理这条运营决定"}, 409)
            return True
        return self._stock_gate(str(todo.get("batch_id") or ""))

    # ---------- GET ----------

    def do_GET(self) -> None:  # noqa: N802
        """GET 入口统一兜底：任何未预料的异常都转成 500 JSON，
        不能让异常冒到 socket 层（实测参数非法会直接把连接掐断）。"""
        try:
            self._inner_get()
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            try:
                self._send_json({"ok": False, "error": f"服务器内部错误：{type(exc).__name__}"}, 500)
            except Exception:
                pass

    @staticmethod
    def _prepare_templates(rows: list[dict[str, Any]]) -> None:
        from .draft import draft_for

        for item in rows:
            title = str(item.get("title") or "")
            detail = str(item.get("detail") or "").strip()
            role = str(item.get("role") or "")
            skus = [sku for sku in re.split(r"[,，、\s]+", str(item.get("sku") or "")) if sku]
            question = draft_for(title, detail, skus, role=role) if title.strip() else ""
            # A price-change alert is an internal notification, including older titles.
            if "价格变动提醒" in title or "价格变更提醒" in title:
                question = ""
            note = str(item.get("note") or "").strip()
            item["supplier_question"] = bool(question and item.get("status") == "open" and note != "人工已线下完成")
            if item.get("status") == "open" and not note:
                item["note"] = question or detail or title
            # A developer's private reply template can carry internal remarks.
            # Use the supplier wording in the cross-role supplier summary.
            if item["supplier_question"]:
                item["supplier_text"] = item["note"] if item.get("template_custom") and role != "developer" else question

    def _supplier_bundle(self, batch_id: str, rows: list[dict[str, Any]], use_ai: bool = False) -> dict[str, Any]:
        questions = [row for row in rows if row.get("supplier_question")]
        lines = list(dict.fromkeys(str(row["supplier_text"]) for row in questions))
        custom = self.store.get_template_draft(0, batch_id, "supplier_group")
        summary = str((custom or {}).get("content") or "")
        if not summary:
            # 没自定义：按本批次实际缺口从标准话术库筛条目。
            # 不能整个 10 条全塞——已经解决的问题会被重复追问（2026-11-12 用户指出）。
            # 只取 role=data 的未完成待办（收款/合作是开发的活，不该问供应商）。
            gap_titles = [
                str(row.get("title") or "")
                for row in rows
                if row.get("status") == "open" and str(row.get("role") or "") != "developer"
            ]
            # 追问模版统一由模型综合生成（资料解析 + 群聊原话 + 缺口），
            # 不再「有待办缺口就只吐一条话术库」——那样看不到资料与群聊的结论
            # （2026-11-16 用户：整理完的资料、供应商说无尺寸图，追问里都没体现）。
            _model_summary = ""
            _llm0 = None
            try:
                from .llm_proxy import ProxyClient as _PC0

                _llm0 = _PC0.from_settings(self.settings)
            except Exception:
                _llm0 = None
            # 先读持久化缓存（todos 轮询也用它，不调模型）
            try:
                _cached_sum = str((self.store.get_ask_cache(batch_id) or {}).get("summary") or "")
            except Exception:
                _cached_sum = ""
            if _cached_sum:
                _model_summary = _cached_sum
            elif _llm0 is not None and use_ai:
                try:
                    from .report_draft import get_supplier_ask_persisted, _report_note_samples

                    _sk0: list[str] = []
                    for _row0 in rows:
                        for _s0 in re.split(r"[,，、\s]+", str(_row0.get("sku") or "")):
                            if _s0 and _s0 not in _sk0:
                                _sk0.append(_s0)
                    _fa0: list[dict[str, Any]] = []
                    _code0 = ""
                    try:
                        import sqlite3 as _sq0

                        _c0 = _sq0.connect(str(self.settings.db_path.parent / "team.db"), timeout=10)
                        _c0.row_factory = _sq0.Row
                        _b0 = _c0.execute(
                            "SELECT file_audit, supplier_code FROM batch_registry WHERE batch_id = ?",
                            (batch_id,),
                        ).fetchone()
                        _c0.close()
                        if _b0:
                            _fa0 = _json.loads(str(_b0["file_audit"] or "[]"))
                            _code0 = str(_b0["supplier_code"] or "")
                    except Exception:
                        _fa0 = []
                    _model_summary, _ = get_supplier_ask_persisted(
                        self.settings.db_path, batch_id, _code0, _sk0, _fa0,
                        _report_note_samples(self.settings.db_path), _llm0, self.store,
                    )
                except Exception as _exc_ask:
                    print("[ask] 追问生成失败:", type(_exc_ask).__name__, str(_exc_ask)[:160], flush=True)
                    _model_summary = ""
            summary = _model_summary or build_supplier_ask(gap_titles)
            if not summary:
                # 没有待办缺口 ≠ 资料已齐备（2026-11-13 用户指出：刚被 @ 声明的批次
                # 还没解析，什么缺口都算不出来，却显示「已齐备」——流程错误）。
                # 正确流程：AI 整理原始资料 + 看群聊供应商原话 → 生成相对应的追问；
                # 已提供合格的不问，已承诺的记录跟进，缺的才问。
                # 只有走过完成流程的批次才允许说「已齐备」。
                import json as _json

                _status = ""
                _code = ""
                _fa: list[dict[str, Any]] = []
                try:
                    import sqlite3 as _sq

                    _cc = _sq.connect(str(self.settings.db_path.parent / "team.db"), timeout=10)
                    _cc.row_factory = _sq.Row
                    _brow = _cc.execute(
                        "SELECT status, file_audit, supplier_code FROM batch_registry WHERE batch_id = ?",
                        (batch_id,),
                    ).fetchone()
                    _cc.close()
                    if _brow:
                        _status = str(_brow["status"] or "active")
                        _code = str(_brow["supplier_code"] or "")
                        _fa = _json.loads(str(_brow["file_audit"] or "[]"))
                except Exception:
                    _fa = []
                if _status in ("ready_for_upload", "uploaded", "audited"):
                    summary = "本批次资料已齐，无需向供应商追问。如仍需补充，点「修改全部追问」自行填写。"
                else:
                    # 持久化增量：source_hash（归属文件集合+最新消息）没变 → 直接用库里的结果；
                    # 变了才调模型重新生成并写回。全量只在第一次跑，后面全走增量。
                    _llm = None
                    if use_ai:
                        try:
                            from .llm_proxy import ProxyClient as _PC

                            _llm = _PC.from_settings(self.settings)
                        except Exception:
                            _llm = None
                    if _llm is not None:
                        try:
                            from .report_draft import get_supplier_ask_persisted, _report_note_samples

                            _skus = []
                            for row in rows:
                                for _s in re.split(r"[,，、\s]+", str(row.get("sku") or "")):
                                    if _s and _s not in _skus:
                                        _skus.append(_s)
                            summary, _from_cache = get_supplier_ask_persisted(
                                self.settings.db_path, batch_id, _code,
                                _skus, _fa, _report_note_samples(self.settings.db_path), _llm,
                                self.store,
                            )
                        except Exception:
                            summary = ""
                    else:
                        summary = ""
                    if not summary:
                        # AI 不可用或没解析出内容：给标准开场追问，不说「已齐备」
                        summary = build_supplier_ask([]) or (
                            "请提供：① 产品尺寸/重量（in/LB）② 1:1 白底图与尺寸图 ③ 价格（DDP/一件代发）"
                            "④ 库存数量 ⑤ 包装是否含中文 ⑥ UPS/FedEx 能否指定"
                        )
        return {
            "batch_id": batch_id,
            "roomid": next((r["roomid"] for r in questions + rows if r.get("roomid")), ""),
            "summary": summary, "custom_draft": bool(custom),
            "todo_ids": [row["id"] for row in questions],
            "items": [{"id": row["id"], "title": row["title"], "role": row["role"],
                       "skus": [s for s in re.split(r"[,，、\s]+", str(row.get("sku") or "")) if s],
                       "draft": row["supplier_text"], "custom": bool(row.get("template_custom") and row["role"] != "developer")}
                      for row in questions],
        }

    def _inner_get(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            self._send_html_with_version(self.frontend / "login.html")
            return
        if path in ("/app", "/app/"):
            if not self._current():
                self.send_response(302)
                self.send_header("Location", "/")
                self.end_headers()
                return
            self._send_html_with_version(self.frontend / "app.html")
            return
        if path == "/team.css":
            self._send_file(self.frontend / "team.css", "text/css; charset=utf-8")
            return
        if path == "/team.js":
            self._send_file(self.frontend / "team.js", "application/javascript; charset=utf-8")
            return
        if path == "/api/client_version":
            # 不要求登录：登录页也要靠它判断要不要自动重载。只返回内容指纹，无敏感信息。
            self._send_json({"ok": True, "version": asset_version(self.frontend)})
            return

        if path == "/api/me":
            user = self._current()
            if not user:
                self._send_json({"ok": False, "logged_in": False}, 401)
                return
            self._send_json({"ok": True, "logged_in": True, "user": user})
            return

        if path == "/api/operations/zero-stock":
            if not self._require():
                return
            query = urllib.parse.parse_qs(parsed.query)
            batch_id = (query.get("batch_id") or [""])[0].strip()
            if batch_id:
                item = self.store.zero_stock_batch(batch_id)
                if item is None:
                    self._send_json({"ok": False, "error": "没有该批次的零库存记录"}, 404)
                else:
                    self._send_json({"ok": True, "item": item})
            else:
                self._send_json({"ok": True, "items": self.store.zero_stock_batches()})
            return

        if path == "/api/todos":
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            status = (query.get("status") or ["open"])[0]
            role = (query.get("role") or [user["role"]])[0]
            if user["role"] != "admin":
                role = user["role"]
            # role=all 表示不过滤（管理员看全员）；普通岗位只能看自己的
            scope = None if role == "all" else role
            items = self.store.todos_for(scope, status)
            self._prepare_templates(items)
            all_open = self.store.todos_for(None, "open")
            self._prepare_templates(all_open)
            by_batch: dict[str, list[dict[str, Any]]] = {}
            for row in all_open:
                if row["supplier_question"] and row.get("batch_id"):
                    by_batch.setdefault(row["batch_id"], []).append(row)
            bundles = {bid: self._supplier_bundle(bid, group) for bid, group in by_batch.items()}
            # 供应商群资料请求：卡片和办理弹窗里要看到**真正要发的草稿**，
            # 不是 sop_engine 写的那句占位说明（「群聊已核验；群消息草稿已生成…」）。
            for row in items:
                title = str(row.get("title") or "")
                if "供应商群资料请求" not in title:
                    continue
                bundle = bundles.get(str(row.get("batch_id") or ""))
                if bundle and bundle.get("summary"):
                    row["detail"] = bundle["summary"]
                    row["note"] = bundle["summary"]
                    row["supplier_question"] = True
            self._send_json({"ok": True, "items": items, "counts": self.store.todo_counts(),
                             "summaries": {bid: b["summary"] for bid, b in bundles.items()},
                             "summary_todo_ids": {bid: b["todo_ids"] for bid, b in bundles.items()}})
            return

        if path == "/api/batches/archived":
            # 已处理批次：本批次当前没有任何未完成待办（含供应商追问）。
            # 只列「确实处理过」的（有群/有聊天记录/走过完成流程），
            # 避免把「刚建出来什么都没有」的空批次也算成已处理。
            user = self._require()
            if not user:
                return
            try:
                import sqlite3 as _sq

                cc = _sq.connect(f"file:{self.settings.db_path}?mode=ro", uri=True, timeout=10)
                rooms_with_msgs = {
                    str(r[0]) for r in cc.execute("SELECT DISTINCT roomid FROM messages WHERE roomid != ''")
                }
                cc.close()
            except Exception:
                rooms_with_msgs = set()
            open_by_batch: dict[str, int] = {}
            for td in self.store.todos_for(None, "open"):
                bid = str(td.get("batch_id") or "")
                if bid:
                    open_by_batch[bid] = open_by_batch.get(bid, 0) + 1
            archived = []
            for b in self.store.list_batch_registry():
                bid = str(b.get("batch_id") or "")
                if not bid or open_by_batch.get(bid):
                    continue
                # 点过「还原」的批次不再列在这里（还在工作流里继续处理）
                if str(b.get("archived_flag") or "") == "restored":
                    continue
                rid = str(b.get("roomid") or "")
                status = str(b.get("status") or "active")
                handled = (
                    status in ("ready_for_upload", "uploaded", "audited")
                    or (rid and rid in rooms_with_msgs)
                )
                if not handled:
                    continue
                archived.append({
                    "batch_id": bid,
                    "supplier_code": str(b.get("supplier_code") or ""),
                    "roomid": rid,
                    "status": status,
                    "distribution": str(b.get("distribution") or ""),
                    "completed_at": str(b.get("completed_at") or ""),
                    "last_seen": str(b.get("last_seen") or ""),
                })
            archived.sort(key=lambda x: x.get("last_seen") or "", reverse=True)
            self._send_json({"ok": True, "batches": archived})
            return

        if path == "/api/materials":
            # AI 已审核资料面板：按批次汇总「已经拿到的全部资料」（图片/文档/表格/压缩包）。
            # 数据来自 archive.db 的 media_files（按 parent_msgid → messages.roomid 归到群），
            # 文件名取消息里的原始 filename，路径取本地 media 文件。
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            only_batch = (query.get("batch_id") or [""])[0].strip().upper()
            try:
                import sqlite3 as _sq

                cc = _sq.connect(f"file:{self.settings.db_path}?mode=ro", uri=True, timeout=15)
                cc.row_factory = _sq.Row
                rows = cc.execute(
                    "SELECT m.roomid, m.msgtime, mf.media_type, mf.file_name, mf.file_path, mf.byte_size, mf.parent_msgid"
                    " FROM media_files mf JOIN messages m ON mf.parent_msgid = m.msgid"
                    " WHERE mf.error IS NULL OR mf.error = ''"
                ).fetchall()
                # 从 raw_json 里补原始文件名（media_files.file_name 常为空）
                name_map: dict[str, str] = {}
                for r in cc.execute("SELECT msgid, raw_json FROM messages WHERE raw_json LIKE '%.%'"):
                    raw = str(r["raw_json"] or "")
                    mm = re.search(r'"filename"\s*:\s*"([^"]+)"', raw)
                    if mm:
                        name_map[str(r["msgid"])] = mm.group(1)
                cc.close()
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": str(exc)[:160]}, 500)
                return
            by_room: dict[str, list[dict[str, Any]]] = {}
            for r in rows:
                rid = str(r["roomid"] or "")
                by_room.setdefault(rid, []).append(dict(r))
            # AI 整理后的文件名：按 SKU 分组走 naming.plan_sku_files（与归档命名同一套规则）
            from .naming import infer_sku_from_name, plan_sku_files

            def _ai_names(file_list: list[dict[str, Any]], batch_skus: list[str]) -> dict[str, str]:
                groups: dict[str, list[dict[str, Any]]] = {}
                fallback_sku = batch_skus[0] if batch_skus else "待定"
                for f in file_list:
                    nm = name_map.get(str(f.get("parent_msgid") or "")) or Path(str(f.get("file_path") or "")).name
                    sku = infer_sku_from_name(nm) or fallback_sku
                    groups.setdefault(sku, []).append({
                        "file_name": nm,
                        "file_path": str(f.get("file_path") or ""),
                        "category": "image" if str(f.get("media_type") or "") == "image" else "doc",
                        "sender_role": "supplier",
                    })
                mapping: dict[str, str] = {}
                for sku, medias in groups.items():
                    try:
                        plan = plan_sku_files({"sku": sku, "media": medias}, self.settings.media_dir)
                        for item in plan.get("files") or []:
                            if item.get("source") and item.get("target_name"):
                                mapping[str(item["source"])] = str(item["target_name"])
                    except Exception:
                        continue
                return mapping
            # 供应商群索引：档案里的 roomid 可能是「声明所在的内部群」（资料整理群），
            # 而资料文件在供应商群里。按供应商缩写优先取供应商群，再退回档案 roomid。
            supplier_room: dict[str, str] = {}
            for g in self.store.list_groups():
                code = str(g.get("supplier_code") or "").strip().upper()
                rid_g = str(g.get("roomid") or "")
                if code and rid_g and code not in supplier_room:
                    supplier_room[code] = rid_g
            out = []
            for b in self.store.list_batch_registry():
                bid = str(b.get("batch_id") or "")
                if only_batch and bid != only_batch:
                    continue
                code_b = str(b.get("supplier_code") or "").strip().upper()
                rid = supplier_room.get(code_b) or str(b.get("roomid") or "")
                files = by_room.get(rid, [])
                items = []
                counts = {"image": 0, "doc": 0, "excel": 0, "archive": 0, "other": 0}
                batch_skus: list[str] = []
                if rid:
                    try:
                        from .sop_extract import skus_from_group_excel

                        batch_skus = skus_from_group_excel(self.settings.db_path, rid, self.settings.media_dir)
                    except Exception:
                        batch_skus = []
                name2ai = _ai_names(files, batch_skus) if files else {}
                # 全量审核结果：每个文件的审核结论（pass/fail/review + issues），按 file_path 建映射
                _seen_intake_paths: set[str] = set()
                # AI 整理文件集：合格直接用原始文件、不合格用处理版（2026-11-16 规则）
                ai_by_name: dict[str, dict[str, Any]] = {}
                try:
                    import json as _json

                    _ai_raw = str(b.get("ai_files") or "")
                    if _ai_raw:
                        for _af in _json.loads(_ai_raw):
                            ai_by_name[str(_af.get("name") or "")] = _af
                            if _af.get("original"):
                                ai_by_name[str(_af["original"])] = _af
                except Exception:
                    ai_by_name = {}
                audit_by_path: dict[str, dict[str, Any]] = {}
                try:
                    import json as _json

                    _audit_raw = str(b.get("file_audit") or "")
                    if _audit_raw:
                        for _a in _json.loads(_audit_raw):
                            _nm = str(_a.get("name") or "")
                            # 顶层文件：name 就是文件名；包内文件：name 是包内路径
                            audit_by_path[_nm] = _a
                            _fp = str(_a.get("file_path") or "")
                            if _fp:
                                audit_by_path[_fp] = _a
                                # 面板 item 没有采集名，只有 file_path/显示名，按 basename 再建一层
                                audit_by_path[Path(_fp).name] = _a
                except Exception:
                    audit_by_path = {}
                # PDF 核对（认证覆盖 / 说明书中文页）——纯文本，有缓存，最多查 4 份
                doc_check_map: dict[str, dict[str, Any]] = {}
                try:
                    from .doc_check import check_cert_coverage_ai_cached

                    # 认证覆盖：优先用 AI 识别（扫描件也能判），结果走缓存，页面只读
                    _cert_client = None
                    try:
                        from .llm_proxy import ProxyClient as _PC

                        _cert_client = _PC.from_settings(self.settings)
                    except Exception:
                        _cert_client = None
                    pdf_files = [f for f in files if str(f.get("file_path") or "").lower().endswith(".pdf")][:4]
                    for _f in pdf_files:
                        _p = str(_f.get("file_path") or "")
                        _nm = name_map.get(str(_f.get("parent_msgid") or "")) or Path(_p).name
                        _up = _nm.upper()
                        if any(k in _up for k in ("CERT", "ETL", "UL", "CE", "NSF", "FCC", "ROHS", "REPORT", "认证", "证书")):
                            _sku0 = batch_skus[0] if batch_skus else ""
                            if _sku0:
                                doc_check_map[_p] = check_cert_coverage_ai_cached(
                                    _p, _sku0, _cert_client, self.settings.reports_dir, cache_only=True
                                )
                except Exception:
                    doc_check_map = {}
                # 图片同款比对（只读缓存，后台补）
                same_map: dict[str, bool | None] = {}
                try:
                    from .image_same import check_same_sku
                    from .model_gateway import TokenHubClient as _THC, load_tokenhub_config as _ltc

                    _imgs = [str(f.get("file_path") or "") for f in files if str(f.get("media_type") or "") == "image"]
                    if len(_imgs) >= 2:
                        _c2 = None
                        try:
                            _c2 = _THC(_ltc(self.settings.credentials))
                        except Exception:
                            _c2 = None
                        _same = check_same_sku(_imgs[:8], _c2, self.settings.reports_dir, limit=0, cache_only=True)
                        for _m in _same.get("mismatch") or []:
                            same_map[_m] = False
                except Exception:
                    same_map = {}
                # 图内中文检测：只测产品图候选，走内容哈希缓存（同图只调一次模型）
                zh_map: dict[str, bool | None] = {}
                try:
                    img_paths = [
                        str(f.get("file_path") or "")
                        for f in files
                        if str(f.get("media_type") or "") == "image"
                    ]
                    if img_paths:
                        from .image_zh import detect_batch
                        from .model_gateway import TokenHubClient, load_tokenhub_config

                        client = None
                        try:
                            client = TokenHubClient(load_tokenhub_config(self.settings.credentials))
                        except Exception:
                            client = None
                        # 页面只读缓存：秒回，不阻塞。真正检测在 regen 后台跑。
                        zh_map = detect_batch(img_paths[:12], client, self.settings.reports_dir,
                                              limit=0, cache_only=True)
                except Exception:
                    zh_map = {}
                # ③ 资料整理群归属文件：供应商群还没发文件、但资料整理群里已归属到本批次的文件，
                # 也要出现在面板（否则 BIQG 这种「群已确认但资料在整理群」的批次显示「没拿到资料」）
                _listed_paths = {str(f.get("file_path") or "") for f in files}
                for _af in (list(ai_by_name.values())):
                    _orig = str(_af.get("original") or "")
                    if not _orig or _orig in _listed_paths or not Path(_orig).exists():
                        continue
                    if _orig in _seen_intake_paths:  # 去重
                        continue
                    _seen_intake_paths.add(_orig)
                    _aud = audit_by_path.get(_orig) or {}
                    _nm2 = str(_af.get("name") or Path(_orig).name)
                    items.append({
                        "name": _nm2,
                        "ai_name": name2ai.get(_orig, ""),
                        "kind": _aud.get("kind") or "other",
                        "size": int(_aud.get("size") or 0),
                        "msgtime": 0,
                        "msgid": "",
                        "idx": 0,
                        "width": _aud.get("width") or 0,
                        "height": _aud.get("height") or 0,
                        "zh": None,
                        "doc_check": None,
                        "same_sku": None,
                        "audit": _aud or None,
                        "ai_final": _af.get("final"),
                        "ai_status": _af.get("status"),
                        "from_intake": True,
                    })
                # 补充：file_audit 里有、但 items（供应商群文件）里没有的记录（资料整理群归属文件），
                # 否则「群已确认但资料在整理群」的批次面板会看起来没资料（2026-11-16）
                _listed2 = {str(it.get("file_path") or ""): 1 for it in items}
                _listed2.update({str(it.get("name") or ""): 1 for it in items})
                for _ap, _aa in list(audit_by_path.items()):
                    if _ap in _listed2:
                        continue
                    _fp2 = str(_aa.get("file_path") or "")
                    _nm3 = str(_aa.get("name") or "")
                    if (_fp2 and _fp2 in _listed2) or (_nm3 and _nm3 in _listed2):
                        continue
                    if not _nm3:
                        continue
                    _listed2[_fp2 or _nm3] = 1
                    _listed2[_nm3] = 1
                    items.append({
                        "name": _nm3,
                        "ai_name": "",
                        "kind": _aa.get("kind") or "other",
                        "size": 0, "msgtime": 0, "msgid": "", "idx": 0,
                        "width": _aa.get("width") or 0, "height": _aa.get("height") or 0,
                        "zh": None, "doc_check": None, "same_sku": None,
                        "audit": _aa,
                        "ai_final": None, "ai_status": None,
                        "from_intake": True,
                    })
                # 同一消息里多个附件：按出现顺序编号，供 /api/attachment/preview/<msgid>/<idx> 预览
                group_idx: dict[str, int] = {}
                for f in sorted(files, key=lambda x: int(x.get("msgtime") or 0), reverse=True):
                    mtype = str(f.get("media_type") or "")
                    name = name_map.get(str(f.get("parent_msgid") or "")) or str(f.get("file_name") or "")
                    suffix = Path(str(f.get("file_path") or "")).suffix.lower()
                    if mtype == "image" or suffix in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
                        kind = "image"
                    elif suffix in (".xlsx", ".xls", ".csv", ".et"):
                        kind = "excel"
                    elif suffix in (".zip", ".rar", ".7z", ".tar", ".gz"):
                        kind = "archive"
                    elif suffix in (".pdf", ".doc", ".docx", ".txt"):
                        kind = "doc"
                    else:
                        kind = "other"
                    counts[kind] = counts.get(kind, 0) + 1
                    if not name:
                        name = "图片（企微无文件名）" if kind == "image" else f"文件 {str(f.get('parent_msgid') or '')[:8]}"
                    pm = str(f.get("parent_msgid") or "")
                    idx = group_idx.get(pm, 0)
                    group_idx[pm] = idx + 1
                    # 图片规格：宽高 + 是否 1:1 + 是否 ≥1000px（用户要按规则核对）
                    width = height = 0
                    if kind == "image":
                        try:
                            from PIL import Image as _Img

                            with _Img.open(str(f.get("file_path") or "")) as _im:
                                width, height = _im.size
                        except Exception:
                            width = height = 0
                    items.append({
                        "name": name,
                        "ai_name": name2ai.get(str(f.get("file_path") or ""), ""),
                        "kind": kind,
                        "size": int(f.get("byte_size") or 0),
                        "msgtime": int(f.get("msgtime") or 0),
                        "msgid": pm,
                        "idx": idx,
                        "width": width,
                        "height": height,
                        "zh": zh_map.get(str(f.get("file_path") or "")),
                        "doc_check": doc_check_map.get(str(f.get("file_path") or "")),
                        "same_sku": same_map.get(str(f.get("file_path") or "")),
                        "audit": audit_by_path.get(name) or audit_by_path.get(str(f.get("file_path") or "")),
                        "ai_final": (ai_by_name.get(name) or ai_by_name.get(str(f.get("file_path") or "")) or {}).get("final"),
                        "ai_status": (ai_by_name.get(name) or ai_by_name.get(str(f.get("file_path") or "")) or {}).get("status"),
                    })
                out.append({
                    "batch_id": bid,
                    "supplier_code": str(b.get("supplier_code") or ""),
                    "roomid": rid,
                    "status": str(b.get("status") or "active"),
                    "distribution": str(b.get("distribution") or ""),
                    "total": len(items),
                    "counts": counts,
                    "items": items[:200],
                })
            self._send_json({"ok": True, "batches": out})
            return

        if path == "/api/batches":
            # 批次档案：群里声明过的全部批次（含没有资料缺口的），带未完成待办数。
            user = self._require()
            if not user:
                return
            try:
                batches = self.store.list_batch_registry()
                # 群名一起带出去，前端下拉可以直接显示「批次 · 群名」
                group_names = {g["roomid"]: (g.get("display_name") or g.get("group_name") or "") for g in self.store.list_groups()}
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": str(exc)[:160]}, 500)
                return
            # 有没有拉到供应商群：缩写能匹配到 supplier_groups 里的群就算有。
            # 没拉群的批次前端要能筛出来单独看（用户要求：加「未拉群」过滤）。
            try:
                from .report_draft import _supplier_rooms

                team_db = Path(self.settings.db_path).parent / "team.db"
            except Exception:
                _supplier_rooms = None
                team_db = None
            for b in batches:
                b["group_display"] = group_names.get(b.get("roomid") or "", "")
                has_group = False
                code = str(b.get("supplier_code") or "").strip()
                if code and _supplier_rooms is not None:
                    try:
                        has_group = bool(_supplier_rooms(team_db, code))
                    except Exception:
                        has_group = False
                # 档案里的 roomid 落在某个已建档群里也算有群——但必须**不是内部群**，
                # 否则所有批次都会因为指向资料整理群/运营部而被判成「有群」。
                rid_b = str(b.get("roomid") or "")
                if not has_group and rid_b and rid_b in group_names:
                    from .report_draft import REPORT_ROOMS as _RR

                    if rid_b not in _RR:
                        # 该群得有供应商身份（supplier_code 或中文名），纯内部通知群不算
                        for _g in self.store.list_groups():
                            if str(_g.get("roomid") or "") == rid_b and (
                                str(_g.get("supplier_code") or "").strip()
                                or str(_g.get("supplier_name") or "").strip()
                            ):
                                has_group = True
                                break
                b["has_group"] = has_group
            self._send_json({"ok": True, "batches": batches})
            return

        if path == "/api/groups":
            # 群列表：每群带未完成待办数，对应界面的第一层
            user = self._require()
            if not user:
                return
            scope_role = None if user.get("role") == "admin" else str(user.get("role") or "")
            self._send_json({"ok": True, "groups": self.store.list_groups(role=scope_role)})
            return

        if path.startswith("/api/group/"):
            # 群工作台：某个群的全部待办（含已处理，前端自行分组展示）
            user = self._require()
            if not user:
                return
            roomid = urllib.parse.unquote(path[len("/api/group/"):]).strip()
            if not roomid:
                self._send_json({"ok": False, "error": "缺少群 ID"}, 400)
                return
            group = self.store.get_group(roomid)
            if not group:
                self._send_json({"ok": False, "error": "群档案不存在"}, 404)
                return
            all_todos = self.store.group_todos(roomid, "all")
            # 按岗位隔离：开发只看到自己岗位的待办，数据只看到数据的。
            # 转派后这条就从原岗位的页面消失——不然开发能替数据点「已收集」，
            # 数据的活被开发顺手关掉，两边状态还串在一起。
            if user.get("role") != "admin":
                all_todos = [t for t in all_todos if str(t.get("role")) == str(user.get("role"))]
            self._prepare_templates(all_todos)
            # 归档状态按批次记：群下所有待办通常属同一批次
            batch_ids = {str(t.get("batch_id") or "") for t in all_todos if t.get("batch_id")}
            archive = {}
            if batch_ids:
                archive = self.store.archive_status(sorted(batch_ids)[0])
            self._send_json({
                "ok": True,
                "group": group,
                "todos": all_todos,
                "archive": archive,
            })
            return

        if path == "/api/app_msg/preview":
            # 生成「发给开发的确认模版」，内容按当前批次填好，发之前人先看一眼
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            batch_id = (query.get("batch_id") or [""])[0].strip()
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            from .wecom_app_msg import find_distribution, render_template

            rows = self.store.todos_for_batch(batch_id)
            roomid = ""
            supplier_code = ""
            for t in rows:
                roomid = str(t.get("roomid") or "")
                supplier_code = supplier_code or str(t.get("supplier_code") or "")
                if roomid:
                    break
            # 批次档案里的缩写更全（没有待办的批次也有）
            if not supplier_code:
                for b in self.store.list_batch_registry():
                    if str(b.get("batch_id") or "") == batch_id:
                        supplier_code = str(b.get("supplier_code") or "")
                        break
            group = self.store.group_by_roomid(roomid) if roomid else None
            supplier_code = supplier_code or str((group or {}).get("supplier_code") or "")
            # 中文名优先取缩写表（人工确认过的简短名），其次群档案
            alias = self.store.get_alias(supplier_code) if supplier_code else None
            supplier_name = (
                str((alias or {}).get("supplier_name") or "").strip()
                or str((group or {}).get("supplier_name") or "").strip()
            )
            # 分销类型从资料整理群/运营部的历史派活消息里学（一部分销/二部分销）
            # 人工补录过的优先（群里学不到的批次靠这个兜底）
            saved_dist = ""
            for b in self.store.list_batch_registry():
                if str(b.get("batch_id") or "") == batch_id:
                    saved_dist = str(b.get("distribution") or "")
                    break
            dist = saved_dist or find_distribution(self.settings.db_path, batch_id)
            self._send_json({
                "ok": True,
                "batch_id": batch_id,
                "content": render_template(
                    supplier_name, supplier_code, batch_id,
                    item_title=dist or "一部分销/二部分销，资料整理群未见声明，请确认",
                ),
                "supplier_name": supplier_name,
                "supplier_code": supplier_code,
                "distribution": dist,
            })
            return

        if path == "/api/batch/naming":
            # 按 SKU 规范给出「原文件 → 目标文件名」的映射，供内网执行器重命名用。
            # 规范来自 naming.plan_sku_files：图片 SKU-1.jpg 主图在前、尺寸图在后，
            # 文档 SKU-manual.pdf / SKU-ETL.pdf。算不出来就返回空，执行器退回原文件名。
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            batch_id = (query.get("batch_id") or [""])[0].strip()
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            items: list[dict[str, str]] = []
            try:
                from pathlib import Path as _P

                todos = self.store.todos_for_batch(batch_id)
                roomid = ""
                for t in todos:
                    roomid = str(t.get("roomid") or "")
                    if roomid:
                        break
                if not roomid:
                    self._send_json({"ok": True, "items": [], "note": "批次没有关联群"})
                    return

                # 该批次的 SKU 集合：优先取 kdocs_rows（每个 SKU 一行），
                # 待办里的 sku 字段常年为空，不能作为唯一来源。
                skus: list[str] = []
                for row in self.store.kdocs_rows(batch_id):
                    s = str(row.get("sku") or "").strip()
                    if s and s not in skus:
                        skus.append(s)
                if not skus:
                    for t in todos:
                        for s in re.split(r"[,，、\s]+", str(t.get("sku") or "")):
                            s = s.strip()
                            if s and s not in skus:
                                skus.append(s)
                if not skus:
                    for t in todos:
                        m = re.search(r"[（(]([A-Za-z0-9][A-Za-z0-9\-]{2,20})[）)]", str(t.get("title") or ""))
                        if m and m.group(1) not in skus:
                            skus.append(m.group(1))

                files = self.store.media_for_room(roomid)

                # 图片按内容分类：白底主图排最前，尺寸图排最后。
                # 文件名是随机 ID 判断不出内容，只能用视觉模型看；结果缓存，
                # 同一张图只分析一次。模型不可用时退回按发送顺序。
                images = [f for f in files if str(f.get("file") or "").lower().endswith(
                    (".jpg", ".jpeg", ".png", ".webp", ".gif"))]
                others = [f for f in files if f not in images]

                img_role: dict[str, str] = {}
                try:
                    import sqlite3 as _sq
                    from concurrent.futures import ThreadPoolExecutor

                    from . import image_analysis as ia
                    from .llm_proxy import ProxyClient

                    aconn = _sq.connect(str(self.store.db_path))
                    ia.ensure_table(aconn)
                    for f in images:
                        hit = ia.cached(aconn, f["file"])
                        if hit:
                            img_role[f["file"]] = hit

                    pending = [f for f in images if f["file"] not in img_role][:12]
                    if pending:
                        client = None
                        try:
                            client = ProxyClient.from_settings(self.settings)
                        except Exception:
                            client = None
                        if client is not None:
                            media_dir = Path(str(self.settings.data_home)) / "media"

                            def _work(item: dict) -> tuple[str, str, str]:
                                r, m = ia.analyze(client, media_dir / str(item["file"]))
                                return str(item["file"]), r, m

                            with ThreadPoolExecutor(max_workers=5) as ex:
                                for name, role, model in ex.map(_work, pending):
                                    if role:
                                        ia.save(aconn, name, role, model)
                                        img_role[name] = role
                    aconn.commit()
                    aconn.close()
                except Exception:
                    img_role = img_role or {}

                order_key = {"白底": 0, "场景": 1, "其他": 2, "尺寸": 3}
                images_sorted = sorted(
                    images, key=lambda f: order_key.get(img_role.get(f["file"], ""), 2)
                )
                ordered = images_sorted

                seq_img: dict[str, int] = {}
                seq_doc: dict[str, int] = {}
                last_owner = ""
                img_no = 0
                doc_no = 0
                # 认不出归属时用批次号做前缀，保证文件名可追溯
                fallback = batch_id or "未命名批次"

                def resolve_owner(f: dict) -> str:
                    name = str(f.get("file") or "").lower()
                    for s in skus:
                        if s.lower() in name:
                            return s
                    ctx = str(f.get("context") or "").lower()
                    for s in skus:
                        if s.lower() in ctx:
                            return s
                    if len(skus) == 1:
                        return skus[0]
                    return ""

                for f in ordered + others:
                    name = str(f.get("file") or "")
                    if not name:
                        continue
                    ext = _P(name).suffix.lower()
                    low = name.lower()
                    owner = resolve_owner(f) or last_owner
                    if owner:
                        last_owner = owner

                    if ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
                        img_no += 1
                        if not owner:
                            items.append({"source_file": name,
                                          "target_name": f"{fallback}-图片{img_no}{ext}",
                                          "target_dir": "", "sku": "", "role": "image"})
                            continue
                        seq_img[owner] = seq_img.get(owner, 0) + 1
                        items.append({"source_file": name,
                                      "target_name": f"{owner} ({seq_img[owner]}){ext}",
                                      "target_dir": "", "sku": owner, "role": "image"})
                    elif ext == ".pdf":
                        doc_no += 1
                        if any(k in low for k in ("manual", "说明书", "通用说明书")):
                            target = f"{owner} 说明书.pdf" if owner else f"{fallback}-说明书{doc_no}.pdf"
                            role = "manual"
                        elif any(k in low for k in ("etl", "ul", "ce", "认证", "证书", "report", "extraction")):
                            target = f"{owner} EXTRACTION.pdf" if owner else f"{fallback}-认证{doc_no}.pdf"
                            role = "certification"
                        else:
                            seq_doc[owner or "_"] = seq_doc.get(owner or "_", 0) + 1
                            n = seq_doc[owner or "_"]
                            target = f"{owner} doc{n}.pdf" if owner else f"{fallback}-文档{doc_no}.pdf"
                            role = "document"
                        items.append({"source_file": name, "target_name": target,
                                      "target_dir": "", "sku": owner, "role": role})
                    elif ext in {".mp4", ".mov", ".avi"}:
                        doc_no += 1
                        items.append({"source_file": name,
                                      "target_name": f"{owner}-video{ext}" if owner else f"{fallback}-视频{doc_no}{ext}",
                                      "sku": owner, "role": "video"})
                    else:
                        # Excel / zip / 其它：按规则命名，不留原始随机名
                        seq_doc[owner or "_"] = seq_doc.get(owner or "_", 0) + 1
                        n = seq_doc[owner or "_"]
                        prefix = owner if owner else fallback
                        items.append({"source_file": name, "target_name": f"{prefix}-文件{n}{ext}",
                                      "sku": owner, "role": "other"})

                # 目标目录照网盘既有规矩：<类目>\<供应商代码>\<SKU>\
                # 参照 供应商图片（德国）\家电\FAJH\SQ-LM1 这种现成结构，
                # 不要自创层级——运营按这个路径找图，少一层就找不到。
                # 类目优先取聊天记录里提到的，没有就按家电兜底。
                g = self.store.group_by_roomid(roomid)
                code = str((g or {}).get("supplier_code") or "").strip() or "未分类"
                category = ""
                joined = " ".join(str(f.get("context") or "") for f in files)
                for name in ("家电", "室内家具", "家具", "户外", "厨具", "宠物"):
                    if name in joined:
                        category = name
                        break
                category = category or "家电"
                for it in items:
                    sku_name = str(it.get("sku") or "")
                    it["target_dir"] = (
                        f"{category}/{code}/{sku_name}" if sku_name else f"{category}/{code}"
                    )
            except Exception as exc:  # noqa: BLE001
                self._send_json({
                    "ok": True, "items": [],
                    "note": f"命名规则未算出（{type(exc).__name__}），按原文件名上传",
                })
                return
            self._send_json({"ok": True, "items": items, "skus": skus})
            return

        if path == "/api/batch/archive":
            if not self._require():
                return
            batch_id = (urllib.parse.parse_qs(parsed.query).get("batch_id") or [""])[0].strip()
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少批次编号"}, 400)
                return
            self._send_json({"ok": True, "archive": self.store.archive_status(batch_id),
                             "review": self.store.archive_review(batch_id)})
            return

        if path == "/api/batch/pending_uploads":
            # 本机执行器轮询：哪些批次被点了「开始上传」但还没传完
            user = self._require()
            if not user:
                return
            items = self.store.pending_uploads()
            # 补上每个批次的 roomid 和供应商代码，执行器据此决定传到哪个目录
            out = []
            for it in items:
                bid = str(it.get("batch_id") or "")
                if self.store.zero_stock_blocked(bid):
                    continue
                room = ""
                code = ""
                for t in self.store.todos_for_batch(bid):
                    room = str(t.get("roomid") or "")
                    if room:
                        break
                if room:
                    g = self.store.group_by_roomid(room)
                    code = str((g or {}).get("supplier_code") or "")
                it["roomid"] = room
                it["supplier_code"] = code
                out.append(it)
            self._send_json({"ok": True, "items": out})
            return

        if path == "/api/group_files":
            # 某群的文件清单，供本机执行器下载后传到内网网盘。
            # 云端只负责列清单和发文件，实际写入 \\192.0.2.42 由内网机器做。
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            roomid = (query.get("roomid") or [""])[0].strip()
            if not roomid:
                self._send_json({"ok": False, "error": "缺少 roomid"}, 400)
                return
            files = self.store.media_for_room(roomid)
            self._send_json({"ok": True, "roomid": roomid, "files": files})
            return

        if path == "/api/media":
            # 下载单个媒体文件（执行器用）。只允许 media 目录下的文件。
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            rel = (query.get("path") or [""])[0].strip()
            base = Path(str(self.settings.data_home)) / "media"
            target = (base / rel).resolve()
            try:
                target.relative_to(base.resolve())
            except ValueError:
                self._send_json({"ok": False, "error": "路径越界"}, 403)
                return
            if not target.is_file():
                self._send_json({"ok": False, "error": "文件不存在"}, 404)
                return
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header(
                "Content-Disposition",
                f"attachment; filename*=UTF-8''{urllib.parse.quote(target.name)}",
            )
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/batch/intake":
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            batch_id = (query.get("batch_id") or [""])[0].strip()
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            self._send_json({"ok": True, "intake": self.store.batch_intake(batch_id)})
            return

        if path == "/api/batch/drafts":
            # 某批次待办对应的追问话术：单独一句 + 合并后的汇总草稿。
            # 数据组复制后人工发到供应商群，点「已收集完成」即关闭待办。
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            batch_id = (query.get("batch_id") or [""])[0].strip()
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            # todos_for 没有 batch_id 参数（之前在这里传了，直接 TypeError → 前端「读取批次追问失败」）
            rows = [r for r in self.store.todos_for(None, "open")
                    if str(r.get("batch_id") or "") == batch_id]
            self._prepare_templates(rows)
            self._send_json({"ok": True, **self._supplier_bundle(batch_id, rows, use_ai=True)})
            return

        if path == "/api/kdocs/write/plan":
            # 「写入表格」按钮：把这一批要写进四张表的内容一次性算好。
            # 有金山应用凭证时前端可直接提交写入；没有就复制/下载后人工粘。
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            batch_id = (query.get("batch_id") or [""])[0].strip()
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            from .kdocs_writer import (
                ACCEPTANCE_COLUMNS,
                ACCEPTANCE_START_COL,
                STOCK_SHEET_NAME,
                SUPPLIER_COLUMNS,
                SUPPLIER_START_COL,
                WORKLOG_COLUMNS,
                build_acceptance_row,
                build_ota_row,
                build_supplier_row,
                build_tsv_line,
                build_worklog_row,
                find_sheet,
                load_ota_schema,
                rows_to_tsv,
            )

            # team.db 没有 batches 表，批次信息从 kdocs_rows 的第一行反推
            ota_rows = self.store.kdocs_rows(batch_id)
            first_fields = (ota_rows[0].get("fields") or {}) if ota_rows else {}
            code_match = re.match(r"[A-Za-z]{2,8}", batch_id)
            batch = {
                "batch_id": batch_id,
                "supplier_code": (code_match.group(0).upper() if code_match else ""),
                "supplier_name": first_fields.get("供应商") or "",
                "category": first_fields.get("大类目") or first_fields.get("细分类目") or "",
                "fields": first_fields,
                "notes": [],
                "priority": "",
                "image_paths": [],
            }
            sku_records = [{"sku": r.get("sku")} for r in ota_rows if r.get("sku")]
            today = datetime.date.today().strftime("%Y/%m/%d")

            # ① 奥塔类目表 / 库存表：必须按**目标子表自己的列序**生成。
            # 每个类目子表字段数不同（66~77 个），套一个通用列序会把尺寸写进「材质」
            # 这种文本列（2026-11-06 用户截图 480 出现在材质）。这里读真实 schema，
            # 按列名逐个取值，公式列留空占位。
            ota_schema = load_ota_schema(self.settings.data_home / "config" / "ota_schema.json")
            ota_sheet_name = (query.get("ota_sheet") or [""])[0].strip() or \
                str((ota_rows[0].get("fields") or {}).get("大类目") if ota_rows else "")
            ota_sheet = find_sheet(ota_schema, ota_sheet_name)
            stock_sheet = find_sheet(ota_schema, STOCK_SHEET_NAME)

            ota_columns: list[str] = []
            ota_lines: list[dict[str, Any]] = []
            if ota_sheet:
                ota_columns = [str(f.get("name") or "") for f in ota_sheet.get("fields") or []]
                for row in ota_rows:
                    merged = dict(row.get("fields") or {})
                    merged.setdefault("供应商SKU", row.get("sku") or "")
                    built = build_ota_row(merged, ota_sheet)
                    built["sku"] = row.get("sku")
                    built["tsv"] = "\t".join(str(built.get(c, "")) for c in ota_columns)
                    ota_lines.append(built)

            stock_columns: list[str] = []
            stock_lines: list[dict[str, Any]] = []
            if stock_sheet:
                stock_columns = [str(f.get("name") or "") for f in stock_sheet.get("fields") or []]
                for row in ota_rows:
                    merged = dict(row.get("fields") or {})
                    merged.setdefault("供应商SKU", row.get("sku") or "")
                    built = build_ota_row(merged, stock_sheet)
                    built["tsv"] = "\t".join(str(built.get(c, "")) for c in stock_columns)
                    stock_lines.append(built)

            # 类目下拉：只留真正的类目子表，排除库存表/备份/上架信息这些
            skip = {"各平台后台库存更新表", "上架信息表", "删除产品", "备份库存表",
                    "上架信息表备份", "一件代发", "上架信息（一部精品）", "废弃上架信息",
                    "Pbing", "旧", "数据表", "是否能指定发FedEx"}
            ota_categories = [str(s.get("name") or "") for s in ota_schema
                              if str(s.get("name") or "") not in skip
                              and not str(s.get("name") or "").startswith("Sheet")]

            # ② 工作日志：一批一行
            worklog = build_worklog_row(batch, sku_records, today)
            # ③ 供应商名称-新：值直接填，不放公式（用户明确不要字典那一项）
            supplier = build_supplier_row(batch)
            # ④ 新品对接：一批一行
            acceptance = build_acceptance_row(batch, sku_records, today)

            self._send_json({
                "ok": True,
                "batch_id": batch_id,
                "write_mode": "auto" if _has_kdocs_app(self.settings) else "manual",
                "ota_categories": ota_categories,
                "ota_sheet": ota_sheet_name if ota_sheet else "",
                "tables": [
                    {
                        "key": "ota",
                        "name": "奥塔类目表" + ("（%s）" % ota_sheet_name if ota_sheet else ""),
                        "columns": ota_columns,
                        "rows": ota_lines,
                        "tsv": "\n".join(r["tsv"] for r in ota_lines) if ota_lines else "",
                        "start_col": "B",
                        "note": ("按「%s」自己的列序生成，从 B 列开始粘" % ota_sheet_name)
                                if ota_sheet else "先选类目子表，再生成可粘贴内容",
                    },
                    {
                        "key": "stock",
                        "name": "库存表（各平台后台库存更新表）",
                        "columns": stock_columns,
                        "rows": stock_lines,
                        "tsv": "\n".join(r["tsv"] for r in stock_lines) if stock_lines else "",
                        "start_col": "B",
                        "note": "固定这一张表，按它的真实 51 列生成，从 B 列开始粘",
                    },
                    {
                        "key": "worklog",
                        "name": "后端-工作日志",
                        "columns": WORKLOG_COLUMNS,
                        "rows": [worklog],
                        "tsv": rows_to_tsv(WORKLOG_COLUMNS, [worklog]),
                        "start_col": "A",
                        "note": "一个批次一行，从 A 列开始粘；B 列截止期带公式，粘贴后自动算",
                    },
                    {
                        "key": "supplier",
                        "name": "供应商名称-新（Sheet2）",
                        "columns": SUPPLIER_COLUMNS,
                        "rows": [supplier],
                        "tsv": rows_to_tsv(SUPPLIER_COLUMNS, [supplier]),
                        "start_col": SUPPLIER_START_COL,
                        "note": "7 列整行粘，从 A 列开始；按表里已有行写法填值",
                    },
                    {
                        "key": "acceptance",
                        "name": "新品对接-整理确认表",
                        "columns": ACCEPTANCE_COLUMNS,
                        "rows": [acceptance],
                        "tsv": rows_to_tsv(ACCEPTANCE_COLUMNS, [acceptance]),
                        "start_col": ACCEPTANCE_START_COL,
                        "note": "数据组只填 M/N/O 三列，从 M 列开始粘；A~L 是开发和运营的列",
                    },
                ],
            })
            return

        if path == "/api/supplier/aliases":
            # 供应商缩写 ↔ 中文名称 对照：给数据组看哪些缩写还没确认过。
            # 开发在群里只发缩写（供应商：GBSUC），中文全称要私聊问，
            # 问到后写进来，下次同一个缩写直接查，不再重复问。
            user = self._require()
            if not user:
                return
            aliases = {a["supplier_code"]: a for a in self.store.list_aliases()}
            seen: dict[str, str] = {}
            for status in ("open", "done"):
                for row in self.store.todos_for(None, status):
                    bid = str(row.get("batch_id") or "")
                    # UNASSIGNED-XXX 是占位批次，前缀不是供应商缩写，别混进名单
                    if bid.upper().startswith("UNASSIGNED"):
                        continue
                    m = re.match(r"[A-Za-z]{2,8}", bid)
                    if m:
                        seen.setdefault(m.group(0).upper(), bid)
            missing = [{"supplier_code": c, "batch_id": b}
                       for c, b in seen.items() if c not in aliases]
            self._send_json({"ok": True, "aliases": list(aliases.values()),
                             "missing": sorted(missing, key=lambda x: x["supplier_code"])})
            return

        if path == "/api/report/finish":
            # 「整理完成汇报」草稿：实时从资料整理群/运营部-后端的最新完成汇报学写法，
            # 再从本批次的群聊、私聊、奥塔表行取事实。
            # 2026-11-16：加持久化缓存（report_cache）——以前每点一次都重新调模型，
            # 连点几次就堆一串几十秒的请求，页面卡死、过很久一起弹窗。
            # 现在：source_hash 没变直接用缓存（毫秒级），变了才重新生成。
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            batch_id = (query.get("batch_id") or [""])[0].strip()
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            # 命中缓存直接返回（除非显式 force=1）
            _force = (query.get("force") or [""])[0] == "1"
            if not _force:
                _cached_report = self.store.get_finish_cache(batch_id)
                if _cached_report and _cached_report.get("text"):
                    self._send_json({"ok": True, **_cached_report, "cached": True})
                    return
            from .report_draft import generate_finish_report

            rows = self.store.kdocs_rows(batch_id)
            first = (rows[0].get("fields") or {}) if rows else {}
            _client = None
            try:
                from .llm_proxy import ProxyClient

                _client = ProxyClient.from_settings(self.settings)
            except Exception:
                _client = None
            rep = generate_finish_report(self.settings.db_path, batch_id, rows, client=_client)
            images = [p for p in (first.get("图片") or []) if p] if isinstance(
                first.get("图片"), (list, tuple)) else []
            payload = {"ok": True, "batch_id": batch_id, "images": images, **rep}
            # 写持久化缓存（source_hash + 生成时间），下次点击毫秒级返回
            try:
                self.store.set_finish_cache(batch_id, payload)
            except Exception:
                pass
            self._send_json(payload)
            return

        if path == "/api/kdocs/write/apply":
            # 「一键写入六表」：在项目页面点一下，直接把当前批次的行写进金山表。
            # 只新增行、不改任何已有内容；没配凭证就明确报错，不假装写成功。
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            batch_id = (query.get("batch_id") or [""])[0].strip()
            if self._stock_gate(batch_id):
                return
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            from .kdocs_api import KdocsError, client_from_config, load_config
            from .kdocs_writer import (
                ACCEPTANCE_COLUMNS,
                SUPPLIER_COLUMNS,
                WORKLOG_COLUMNS,
                assert_no_formula,
                build_acceptance_row,
                build_supplier_row,
                build_worklog_row,
            )

            cfg = load_config(_kdocs_config_path(self.settings))
            if not cfg:
                self._send_json({
                    "ok": False,
                    "error": "未配置金山应用凭证，无法自动写入",
                    "howto": [
                        "打开 open.wps.cn → 开发者后台 → 创建「企业自建应用」",
                        "在权限管理里申请表格/多维表读写权限，然后发布应用并审核通过",
                        "在应用信息里拿到 AppID 和 AppSecret，填进服务器 config/kdocs_app.json",
                        "在开发者后台把这几张表授权给该应用（文件级读写权限）",
                    ],
                    "write_mode": "manual",
                }, 400)
                return

            ota_rows = self.store.kdocs_rows(batch_id)
            first_fields = (ota_rows[0].get("fields") or {}) if ota_rows else {}
            code_match = re.match(r"[A-Za-z]{2,8}", batch_id)
            empty_batch = {
                "batch_id": batch_id,
                "supplier_code": (code_match.group(0).upper() if code_match else ""),
                "supplier_name": first_fields.get("供应商") or "",
                "category": first_fields.get("大类目") or first_fields.get("细分类目") or "",
                "fields": first_fields,
                "notes": [],
                "priority": "",
                "image_paths": [],
            }
            sku_records = [{"sku": r.get("sku")} for r in ota_rows if r.get("sku")]
            today = datetime.date.today().strftime("%Y/%m/%d")
            tables_cfg = cfg.get("tables") or {}

            # 第五个值是起始列（0-based）：新品对接表数据组只碰 M/N/O，
            # 从 M 列（index 12）开始写，A~L 留给开发和运营。
            plan = [
                ("worklog", "后端-工作日志", WORKLOG_COLUMNS,
                 [build_worklog_row(empty_batch, sku_records, today)], 0),
                ("supplier", "供应商名称-新", SUPPLIER_COLUMNS,
                 [build_supplier_row(empty_batch)], 0),
                ("acceptance", "新品对接-整理确认表", ACCEPTANCE_COLUMNS,
                 [build_acceptance_row(empty_batch, sku_records, today)], 12),
            ]

            client = client_from_config(cfg)
            results = []
            try:
                for key, name, columns, rows, col0 in plan:
                    tbl = tables_cfg.get(key) or {}
                    if not tbl.get("file_id"):
                        results.append({"key": key, "name": name, "written": 0,
                                        "skipped": "配置里没有给这张表的 file_id"})
                        continue
                    bad = [c for row in rows for c in assert_no_formula(row)]
                    if bad:
                        results.append({"key": key, "name": name, "written": 0,
                                        "error": "含公式列，已拦截：%s" % "、".join(sorted(set(bad)))})
                        continue
                    grid = [[row.get(c, "") for c in columns] for row in rows]
                    start = tbl.get("start_row")
                    if start is None:
                        start = _next_free_row(client, tbl["file_id"], int(tbl.get("sheet_id") or 1))
                    client.append_rows(tbl["file_id"], int(tbl.get("sheet_id") or 1),
                                       grid, int(start), int(col0))
                    results.append({"key": key, "name": name, "written": len(grid),
                                    "row": int(start) + 1})

                # 奥塔表是多维表，必须知道写哪个类目子表，没配就跳过（不猜）
                ota_cfg = tables_cfg.get("ota") or {}
                if ota_cfg.get("file_id") and ota_cfg.get("sheet_id") and ota_rows:
                    records = []
                    for row in ota_rows:
                        fields = row.get("fields") or {}
                        payload = {k: v for k, v in fields.items()
                                   if k and v not in (None, "", []) and k not in
                                   {"供应商", "销售状态", "库存数", "库存预警", "价格",
                                    "大类目", "细分类目", "最后更新时间"}}
                        records.append({"fields_value": json.dumps(payload, ensure_ascii=False)})
                    client.dbsheet_create_records(ota_cfg["file_id"], ota_cfg["sheet_id"], records)
                    results.append({"key": "ota", "name": "奥塔表（库存运营表）",
                                    "written": len(records)})
                else:
                    results.append({"key": "ota", "name": "奥塔表（库存运营表）", "written": 0,
                                    "skipped": "多维表要按类目选子表，配置里没指定 file_id/sheet_id"})
            except KdocsError as exc:
                self._send_json({"ok": False, "error": str(exc), "tables": results}, 502)
                return

            written = sum(int(r.get("written") or 0) for r in results)
            try:
                self.store.set_archive_status(
                    batch_id, kdocs_status="written",
                    note="六表已写入 %d 行" % written,
                    by=str((user or {}).get("username") or ""),
                )
            except Exception:
                pass
            self._send_json({"ok": True, "batch_id": batch_id, "written": written,
                             "tables": results})
            return

        if path == "/api/kdocs/rows":
            # 某批次的待写入行 + 拼好的 Tab 分隔串，供前端「一键复制一行」
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            batch_id = (query.get("batch_id") or [""])[0].strip()
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            from .kdocs_writer import STANDARD_ORDER, build_tsv_line

            rows = self.store.kdocs_rows(batch_id)
            for row in rows:
                row["tsv"] = build_tsv_line(row.get("fields") or {})
            self._send_json({"ok": True, "rows": rows, "columns": STANDARD_ORDER})
            return

        if path == "/api/kdocs/export":
            # 导出该批次的待写入行为 xlsx，供多维表「导入」使用
            # （多维表不接受 Tab 分列的整行粘贴，只能走导入）
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            batch_id = (query.get("batch_id") or [""])[0].strip()
            if self._stock_gate(batch_id):
                return
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            try:
                from io import BytesIO

                from openpyxl import Workbook

                from .kdocs_writer import STANDARD_ORDER

                rows = self.store.kdocs_rows(batch_id)
                if not rows:
                    self._send_json({"ok": False, "error": "这批没有可导出的行（资料未齐或未生成）"}, 400)
                    return
                wb = Workbook()
                ws = wb.active
                ws.title = "待写入"
                ws.append(STANDARD_ORDER)
                for row in rows:
                    fields = row.get("fields") or {}
                    line = []
                    for col in STANDARD_ORDER:
                        value = fields.get(col)
                        if value is None:
                            line.append("")
                        elif isinstance(value, (list, tuple)):
                            line.append("、".join(str(v) for v in value))
                        else:
                            line.append(value)
                    ws.append(line)
                buf = BytesIO()
                wb.save(buf)
                data = buf.getvalue()
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": f"生成失败：{type(exc).__name__}: {exc}"}, 500)
                return
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
            self.send_header("Content-Disposition", f'attachment; filename="kdocs_{batch_id}.xlsx"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/acceptances":
            user = self._require()
            if not user:
                return
            status = urllib.parse.parse_qs(parsed.query).get("status", ["unaudited"])[0]
            self._send_json({"ok": True, "items": self.store.acceptances_for(status)})
            return

        if path.startswith("/api/todo/dialog/"):
            user = self._require()
            if not user:
                return
            try:
                todo_id = int(path.strip("/").split("/")[3])
            except (IndexError, ValueError):
                self._send_json({"ok": False, "error": "待办编号不对"}, 400)
                return
            self._send_json({"ok": True, "items": self.store.dialog_for(todo_id)})
            return

        if path == "/api/messages":
            user = self._require()
            if not user:
                return
            # 主群是开发+数据+供应商，运营不在，因此运营看不到聊天记录
            if user["role"] == "operations":
                self._send_json({"ok": False, "error": "该群不含运营，无权查看聊天记录"}, 403)
                return
            from .team_messages import list_direct_contacts, list_group_rooms, recent_messages

            query = urllib.parse.parse_qs(parsed.query)
            limit = (query.get("limit") or ["100"])[0]
            batch = (query.get("batch") or [""])[0]
            roomid = (query.get("roomid") or [""])[0]
            scope = (query.get("scope") or ["all"])[0]
            # 私聊用 user 而不是 roomid：私聊消息的 roomid 是空串，
            # 拿人名当 roomid 去查会一条都查不到（选 Member8950a 显示 3 条、点进去空白就是这个原因）。
            user_filter = (query.get("user") or [""])[0]
            # limit 来自 URL，可能是 abc / -5 / 1e9。直接 int() 会抛 ValueError
            # 把整个请求打断（实测 limit=abc 时服务端直接断开连接）。
            try:
                limit_n = int(str(limit).strip())
            except (TypeError, ValueError):
                limit_n = 100
            items = recent_messages(
                self.settings.db_path,
                limit=limit_n,
                batch_id=batch,
                roomid=roomid,
                scope=scope,
                user=user_filter,
            )
            self._send_json({"ok": True, "items": items})
            return

        if path == "/api/messages/contacts":
            # 消息记录页的下拉选项：有哪些群、有哪些私聊对象
            user = self._require()
            if not user:
                return
            if user["role"] == "operations":
                self._send_json({"ok": False, "error": "该群不含运营，无权查看聊天记录"}, 403)
                return
            from .team_messages import list_direct_contacts, list_group_rooms

            rooms = list_group_rooms(self.settings.db_path)
            by_room = {str(r["roomid"]): {"roomid": str(r["roomid"]),
                                          "count": r["count"], "last": r["last"]}
                       for r in rooms}
            # 群名从团队库补；没登记的群用 roomid 尾部兜底
            name_by_room = {}
            try:
                for g in self.store.list_groups():
                    rid = str(g.get("roomid") or "")
                    name_by_room[rid] = str(g.get("group_name") or "")
                    # 档案里有名字、但还没采到消息的群也要列出来：
                    # 01 刚被拉进群时就是这个状态，下拉里看不到会以为没进来。
                    if rid and rid not in by_room and name_by_room[rid]:
                        by_room[rid] = {"roomid": rid, "count": 0, "last": 0}
            except Exception:
                pass
            groups = [
                {
                    "roomid": r["roomid"],
                    # 拿不到真实群名就老实标「未确认」，不要用推测的名字糊弄人。
                    # 消息原始数据里没有 roomname 字段，系统确实没有群名来源。
                    "name": name_by_room.get(r["roomid"]) or ("未确认群名 · " + r["roomid"][-6:]),
                    "confirmed": bool(name_by_room.get(r["roomid"])),
                    "count": r["count"],
                    "last": r["last"],
                }
                for r in by_room.values()
            ]
            # 有消息的排前面，0 条的在后面按名字排
            groups.sort(key=lambda x: (-int(x["count"] or 0), str(x["name"])))
            self._send_json({
                "ok": True,
                "groups": groups,
                "direct": _normalize_contacts(
                    list_direct_contacts(self.settings.db_path), self.settings
                ),
            })
            return

        if path.startswith("/api/attachment/normalized/"):
            # 「AI 整理后」的图片：做真正的规格化处理（补白 1:1 + 放大到 1000+ + 转 jpg）
            # 这样原始文件和 AI 整理后的预览才看得出区别，不是同一张图。
            user = self._require()
            if not user:
                return
            if user["role"] == "operations":
                self._send_json({"ok": False, "error": "无权查看"}, 403)
                return
            from .team_messages import attachment_file

            qs = urllib.parse.parse_qs(parsed.query)
            entry = (qs.get("entry") or [""])[0]
            parts = path.split("?")[0].strip("/").split("/")
            if len(parts) < 5:
                self._send_json({"ok": False, "error": "参数不全"}, 400)
                return
            msgid = parts[3]
            try:
                index = int(parts[4])
            except ValueError:
                self._send_json({"ok": False, "error": "附件编号不对"}, 400)
                return
            media_roots = [
                Path(self.settings.data_home) / "data" / "media",
                Path(self.settings.data_home) / "media",
            ]
            info = None
            for _root in media_roots:
                info = attachment_file(self.settings.db_path, msgid, index, media_root=_root)
                if info and info.get("path") and Path(str(info["path"])).exists():
                    break
            if not info or not info.get("path") or not Path(str(info["path"])).exists():
                self._send_json({"ok": False, "error": "文件不存在"}, 404)
                return
            try:
                if entry:
                    from . import archive_preview

                    raw = _read_entry_smart(Path(str(info["path"])), entry)
                else:
                    raw = Path(str(info["path"])).read_bytes()
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": f"读取失败：{type(exc).__name__}"}, 400)
                return
            try:
                from .image_process import normalize_product_image

                # 传文件名：用于判断是不是截图/表格（那类不裁剪）
                _disp_name = entry.rsplit("/", 1)[-1] if entry else Path(str(info["path"])).name
                data, meta = normalize_product_image(raw, name=_disp_name)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": f"处理失败：{type(exc).__name__}"}, 500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Normalize-Info", urllib.parse.quote(str(meta.get("final") or "")))
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/api/attachment/raw/"):
            # 包内子文件原始字节流（图片直接给 <img>，避免 base64 塞 JSON）
            user = self._require()
            if not user:
                return
            if user["role"] == "operations":
                self._send_json({"ok": False, "error": "无权查看"}, 403)
                return
            from .team_messages import attachment_file

            parts = path.split("?")[0].strip("/").split("/")
            # parts = [api, attachment, raw, msgid, idx]（query 已剥离）
            if len(parts) < 5:
                self._send_json({"ok": False, "error": "参数不全"}, 400)
                return
            msgid, index = parts[3], parts[4]
            try:
                index = int(index)
            except ValueError:
                self._send_json({"ok": False, "error": "附件编号不对"}, 400)
                return
            # 媒体可能落 data/media 或老的 agent_home/media，两个都试（按顺序取第一个存在的）
            media_roots = [
                Path(self.settings.data_home) / "data" / "media",
                Path(self.settings.data_home) / "media",
            ]
            info = None
            for _root in media_roots:
                info = attachment_file(self.settings.db_path, msgid, index, media_root=_root)
                if info and info.get("path") and Path(str(info["path"])).exists():
                    break
            file_path = Path(info["path"]) if info and info.get("path") else None
            if not file_path or not file_path.exists():
                self._send_json({"ok": False, "error": "文件不存在"}, 404)
                return
            qs = urllib.parse.parse_qs(parsed.query)
            entry = (qs.get("entry") or [""])[0]
            if not entry:
                # entry 为空 = 顶层附件本体。之前这里直接 400「缺少 entry」，
                # 导致 PDF 逐页渲染、图片原图全都调不通（预览窗只剩破图）。
                # 现在按本体类型分流：PDF 按页渲染 / 其他直出原文件。
                if file_path.suffix.lower() == ".pdf":
                    import fitz

                    page_no = int((qs.get("page") or ["1"])[0])
                    doc = fitz.open(str(file_path))
                    if page_no < 1 or page_no > doc.page_count:
                        self._send_json({"ok": False, "error": f"页码超出范围（共 {doc.page_count} 页）"}, 400)
                        return
                    pix = doc[page_no - 1].get_pixmap(dpi=110)
                    png = pix.tobytes("png")
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png)))
                    self.end_headers()
                    self.wfile.write(png)
                    return
                # 图片/其他：直出原文件
                try:
                    data = file_path.read_bytes()
                except OSError:
                    self._send_json({"ok": False, "error": "读取失败"}, 500)
                    return
                mime = {
                    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
                }.get(file_path.suffix.lower(), "application/octet-stream")
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            try:
                from . import archive_preview

                if entry.lower().endswith(".pdf"):
                    # zip 内 pdf 按页渲染
                    import fitz

                    page_no = int((qs.get("page") or ["1"])[0])
                    data = _read_entry_smart(file_path, entry)
                    doc = fitz.open(stream=data, filetype="pdf")
                    if page_no < 1 or page_no > doc.page_count:
                        self._send_json({"ok": False, "error": f"页码超出范围（共 {doc.page_count} 页）"}, 400)
                        return
                    pix = doc[page_no - 1].get_pixmap(dpi=110)
                    png = pix.tobytes("png")
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png)))
                    self.end_headers()
                    self.wfile.write(png)
                    return
                if file_path.suffix.lower() == ".pdf":
                    # 本体 pdf 按页渲染
                    import fitz

                    page_no = int((qs.get("page") or ["1"])[0])
                    doc = fitz.open(str(file_path))
                    if page_no < 1 or page_no > doc.page_count:
                        self._send_json({"ok": False, "error": f"页码超出范围（共 {doc.page_count} 页）"}, 400)
                        return
                    pix = doc[page_no - 1].get_pixmap(dpi=110)
                    png = pix.tobytes("png")
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png)))
                    self.end_headers()
                    self.wfile.write(png)
                    return
                if entry.lower().endswith(".pdf"):
                    # PDF 按页渲染成 PNG（扫描件也能看）
                    import fitz

                    page_no = int((qs.get("page") or ["1"])[0])
                    data = _read_entry_smart(file_path, entry)
                    doc = fitz.open(stream=data, filetype="pdf")
                    if page_no < 1 or page_no > doc.page_count:
                        self._send_json({"ok": False, "error": f"页码超出范围（共 {doc.page_count} 页）"}, 400)
                        return
                    pix = doc[page_no - 1].get_pixmap(dpi=110)
                    png = pix.tobytes("png")
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png)))
                    self.end_headers()
                    self.wfile.write(png)
                    return
                data = _read_entry_smart(file_path, entry)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": str(exc)[:120]}, 500)
                return
            esuffix = Path(entry).suffix.lower()
            mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}.get(esuffix, "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/api/attachment/preview/"):
            # 附件内容预览：xlsx 全量转表格、zip 列清单且条目可点击、图片返回 dataURI；只读不改
            user = self._require()
            if not user:
                return
            if user["role"] == "operations":
                self._send_json({"ok": False, "error": "无权查看"}, 403)
                return
            from .team_messages import attachment_file, resolve_media_path

            qs = urllib.parse.parse_qs(parsed.query)
            entry = (qs.get("entry") or [""])[0]
            parts = path.split("?")[0].strip("/").split("/")
            # parts = [api, attachment, preview, msgid, idx]（query 已剥离）
            if len(parts) < 5:
                self._send_json({"ok": False, "error": "参数不全"}, 400)
                return
            msgid = parts[3]
            try:
                index = int(parts[4])
            except ValueError:
                self._send_json({"ok": False, "error": "附件编号不对"}, 400)
                return
            # 媒体根目录以 AGENT_MEDIA_DIR 为准（容器里是 /app/media），
            # 老布局 data/media 作为兜底候选
            media_root = Path(self.settings.media_dir)
            if not media_root.exists():
                media_root = Path(self.settings.data_home) / "data" / "media"
            info = attachment_file(self.settings.db_path, msgid, index, media_root=media_root)
            file_path = Path(info["path"]) if info and info.get("path") else None
            if not file_path or not file_path.exists():
                self._send_json({
                    "ok": False,
                    "error": "文件不存在或未下载到服务器",
                    "debug": {
                        "msgid": msgid, "index": index,
                        "record_found": bool(info),
                        "record_path": (info or {}).get("path") or "",
                        "exists": bool(file_path and file_path.exists()),
                    },
                }, 404)
                return
            name = file_path.name
            suffix = file_path.suffix.lower()
            rows, entries, note = [], [], ""
            data_uri = ""
            try:
                import io

                from . import archive_preview

                is_archive = bool(archive_preview._kind(name))
                if entry and is_archive:
                    # 压缩包内子文件预览（支持嵌套压缩包）
                    data = _read_entry_smart(file_path, entry)
                    ename = Path(entry).name
                    esuffix = Path(ename).suffix.lower()
                    esufs = "".join(Path(ename).suffixes[-2:]).lower()
                    if esuffix in (".xlsx", ".xls"):
                        from openpyxl import load_workbook

                        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
                        ws = wb.active
                        for row in ws.iter_rows(min_row=1, max_row=2000, max_col=40, values_only=True):
                            rows.append(["" if v is None else str(v) for v in row])
                        note = f"包内文件「{ename}」前 {len(rows)} 行"
                    elif esuffix in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
                        # 包内图片不要 base64（19MB 图会变成 25MB 字符串，浏览器直接卡死）。
                        # 返回 raw 地址，让 <img> 自己流式加载。
                        self._send_json({
                            "ok": True, "kind": "image", "name": name,
                            "note": f"包内图片「{ename}」",
                            "raw_url": "/api/attachment/raw/" + urllib.parse.quote(str(msgid)) + "/" + str(index)
                                       + "?entry=" + urllib.parse.quote(str(entry)),
                        })
                        return
                    elif archive_preview._kind(ename):
                        src = io.BytesIO(data)
                        src.name = ename
                        entries = archive_preview.list_entries(src)
                        note = f"嵌套压缩包「{ename}」内 {len(entries)} 个文件"
                    elif esuffix == ".pdf":
                        import fitz

                        pdoc = fitz.open(stream=data, filetype="pdf")
                        pdf_pages = pdoc.page_count
                        pdoc.close()
                        self._send_json({"ok": True, "kind": "pdf", "pdf_entry": entry,
                                         "name": name, "note": f"包内 PDF「{ename}」共 {pdf_pages} 页",
                                         "pages": pdf_pages})
                        return
                    else:
                        note = f"包内文件「{ename}」为 {esufs or '未知'} 格式，暂不支持在线预览"
                elif entry:
                    self._send_json({
                        "ok": False,
                        "error": "该附件不是压缩包，无包内文件",
                        "debug": {
                            "name": name, "suffix": suffix,
                            "is_archive": is_archive,
                            "entry": entry,
                            "file_path": str(file_path),
                            "exists": file_path.exists(),
                        },
                    }, 400)
                    return
                elif is_archive:
                    entries = archive_preview.list_entries(file_path)
                    note = f"压缩包内 {len(entries)} 个文件（蓝色文件名可点击预览）"
                elif suffix in (".xlsx", ".xls"):
                    from openpyxl import load_workbook

                    wb = load_workbook(io.BytesIO(file_path.read_bytes()), read_only=True, data_only=True)
                    ws = wb.active
                    for row in ws.iter_rows(min_row=1, max_row=2000, max_col=40, values_only=True):
                        rows.append(["" if v is None else str(v) for v in row])
                    note = f"工作表「{ws.title}」前 {len(rows)} 行"
                elif suffix in (".docx", ".docm", ".dotx"):
                    # Word：docx 本质是 zip，抽 word/document.xml 的文本段落（不改原文件）
                    try:
                        import re as _re
                        import zipfile as _zip

                        with _zip.ZipFile(str(file_path)) as _z:
                            _xml = _z.read("word/document.xml").decode("utf-8", "ignore")
                        _paras = []
                        for _p in _re.split(r"</w:p>", _xml):
                            _ts = _re.findall(r"<w:t[^>]*>(.*?)</w:t>", _p, _re.S)
                            _line = "".join(_ts).strip()
                            if _line:
                                import html as _html

                                _paras.append(_html.unescape(_line))
                        self._send_json({
                            "ok": True, "kind": "text", "name": name,
                            "note": f"Word 文档，共 {len(_paras)} 段",
                            "text": "\n".join(_paras[:400]) or "（文档里没有可显示的文本）",
                        })
                        return
                    except Exception as _exc:
                        self._send_json({"ok": False, "error": f"Word 解析失败：{type(_exc).__name__}"}, 200)
                        return
                elif suffix in (".txt", ".csv", ".md", ".json", ".log"):
                    try:
                        _raw = file_path.read_text(encoding="utf-8", errors="replace")
                    except Exception:
                        _raw = file_path.read_bytes().decode("gb18030", "replace")
                    _lines = _raw.splitlines()
                    self._send_json({
                        "ok": True, "kind": "text", "name": name,
                        "note": f"文本文件，共 {len(_lines)} 行",
                        "text": "\n".join(_lines[:800]),
                    })
                    return
                elif suffix in (".doc", ".xls", ".ppt", ".wps", ".et", ".dps", ".rar", ".7z"):
                    self._send_json({
                        "ok": True, "kind": "unsupported", "name": name,
                        "note": f"{suffix.lstrip('.').upper()} 格式暂不支持在线预览，请下载后用对应软件打开。",
                    })
                    return
                elif suffix in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
                    # 图片：不走 base64（大图会撑爆响应），返回 raw 地址让前端直接 <img>
                    self._send_json({
                        "ok": True, "kind": "image", "name": name,
                        "raw_url": "/api/attachment/raw/" + urllib.parse.quote(str(msgid)) + "/" + str(index),
                        "note": f"图片（{suffix.lstrip('.')}）",
                    })
                    return
                elif suffix == ".pdf":
                    import fitz

                    pdoc = fitz.open(str(file_path))
                    pdf_pages = pdoc.page_count
                    pdoc.close()
                    self._send_json({"ok": True, "kind": "pdf", "pdf_entry": "",
                                     "name": name, "note": f"PDF 共 {pdf_pages} 页", "pages": pdf_pages})
                    return
                else:
                    note = "该格式暂不支持在线预览"
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": f"解析失败：{str(exc)[:120]}"}, 500)
                return
            self._send_json({
                "ok": True, "name": name, "kind": "image" if data_uri else ("table" if rows else ("zip" if entries else "other")),
                "note": note, "rows": rows, "entries": entries[:300], "data_uri": data_uri,
            })
            return

        if path.startswith("/api/attachment/"):
            # 预览/下载某条消息的附件：/api/attachment/<msgid>/<index>
            user = self._require()
            if not user:
                return
            if user["role"] == "operations":
                self._send_json({"ok": False, "error": "无权查看"}, 403)
                return
            from .team_messages import attachment_file

            parts = path.strip("/").split("/")
            if len(parts) < 4:
                self._send_json({"ok": False, "error": "参数不全"}, 400)
                return
            msgid = parts[2]
            try:
                index = int(parts[3])
            except ValueError:
                self._send_json({"ok": False, "error": "附件编号不对"}, 400)
                return
            info = attachment_file(self.settings.db_path, msgid, index)
            if not info or not info["path"]:
                self._send_json({"ok": False, "error": "文件不存在或未下载到本地"}, 404)
                return
            file_path = Path(info["path"])
            if not file_path.exists():
                self._send_json({"ok": False, "error": "文件已不存在于服务器"}, 404)
                return
            data = file_path.read_bytes()
            content_type = "image/jpeg" if info["type"] == "image" else "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'inline; filename="{file_path.name}"')
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/feedback":
            user = self._require()
            if not user:
                return
            self._send_json({"ok": True, "items": self.store.feedback_for(user["id"], user["role"])})
            return

        if path == "/api/suggestions":
            user = self._require()
            if not user:
                return
            query = urllib.parse.parse_qs(parsed.query)
            status = (query.get("status") or ["all"])[0]
            left = {"user_id": user["id"], "role": user["role"]}
            self._send_json({"ok": True, "items": self.store.suggestions_for(
                left["user_id"], left["role"], status)})
            return

        if path == "/api/changes":
            user = self._require()
            if not user:
                return
            self._send_json({"ok": True, "items": self.store.changes_for(user["id"], user["role"])})
            return

        if path == "/api/admin/overview":
            user = self._require("admin")
            if not user:
                return
            self._send_json({
                "ok": True,
                "stats": self.store.stats(),
                "pending": self.store.pending_users(),
                "users": self.store.all_users(),
                "todos": self.store.todos_for(None, "open"),
            })
            return

        self.send_error(404, "not found")

    # ---------- POST ----------

    def do_POST(self) -> None:  # noqa: N802
        """POST 入口统一兜底，理由同 do_GET。"""
        try:
            self._inner_post()
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            try:
                self._send_json({"ok": False, "error": f"服务器内部错误：{type(exc).__name__}"}, 500)
            except Exception:
                pass

    def _inner_post(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = _json_body(self)

        if path == "/api/register":
            result = self.store.register(
                str(body.get("username") or ""),
                str(body.get("password") or ""),
                str(body.get("display_name") or ""),
                str(body.get("role") or ""),
            )
            self._send_json(result, 200 if result.get("ok") else 400)
            return

        if path == "/api/login":
            result = self.store.login(str(body.get("username") or ""), str(body.get("password") or ""))
            if not result.get("ok"):
                self._send_json(result, 400)
                return
            self._send_json(result, cookie=result.pop("token"))
            return

        if path == "/api/logout":
            self.store.logout(_cookie_token(self))
            self._send_json({"ok": True}, cookie="")
            return

        if path == "/api/operations/zero-stock":
            user = self._require()
            if not user:
                return
            if user["role"] != "operations":
                self._send_json({"ok": False, "error": "请使用运营账号确认补货计划"}, 403)
                return
            batch_id = str(body.get("batch_id") or "").strip()
            decision = str(body.get("decision") or "").strip()
            note = body.get("note", "")
            if not batch_id or decision not in {"has_plan", "no_plan"} or not isinstance(note, str) or len(note) > 500:
                self._send_json({"ok": False, "error": "请选择批次与补货决定，说明限 500 字"}, 400)
                return
            expected_skus = body.get("expected_skus")
            if not isinstance(expected_skus, list) or not expected_skus or not all(
                isinstance(sku, str) and sku.strip() for sku in expected_skus
            ):
                self._send_json({"ok": False, "error": "请刷新批次并核对已列出的零库存 SKU"}, 400)
                return
            if not self.store.zero_stock_batch(batch_id):
                self._send_json({"ok": False, "error": "没有该批次的零库存记录"}, 404)
                return
            actor = str(user.get("display_name") or user["username"])
            if actor != user["username"]:
                actor = f"{actor}（{user['username']}）"
            try:
                item = self.store.set_zero_stock_decision(
                    batch_id, decision, actor, note.strip(), expected_skus=expected_skus
                )
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 409)
                return
            self._send_json({"ok": True, "item": item})
            return

        if path == "/api/app_msg/send":
            # 通过企微应用把确认模版推给开发。全自动，不需要人确认。
            # 注意：Member8950a 那边显示发送方是应用，不是 01 本人（企微不支持以员工身份发）。
            user = self._require()
            if not user:
                return
            batch_id = str(body.get("batch_id") or "").strip()
            if not batch_id:
                self._send_json({"ok": False, "error": "发送前需要批次编号"}, 400)
                return
            if self._stock_gate(batch_id):
                return
            touser = str(body.get("touser") or "").strip()
            content = str(body.get("content") or "").strip()
            if not touser or not content:
                self._send_json({"ok": False, "error": "缺少收件人或内容"}, 400)
                return
            try:
                from .wecom_app_msg import send_text

                resp = send_text(self.settings.credentials, touser, content)
                self._send_json({
                    "ok": True,
                    "touser": touser,
                    "msgid": resp.get("msgid"),
                    "sent_at": resp.get("_sent_at"),
                })
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": str(exc)[:300]}, 500)
            return

        if path == "/api/batch/naming_adjust":
            # 人对命名有意见时用一句话修正，例如「第 3 张是 OJWFJUU52XA 的图」
            # 「文件 5 改成说明书」。模型只负责把话解析成「改哪个 + 改成什么」，
            # 具体重命名仍按规则重算，避免模型编出不存在的文件名。
            user = self._require()
            if not user:
                return
            batch_id = str(body.get("batch_id") or "").strip()
            instruction = str(body.get("instruction") or "").strip()
            current = body.get("items") or []
            if not batch_id or not instruction:
                self._send_json({"ok": False, "error": "缺少参数"}, 400)
                return
            try:
                from .llm_proxy import ProxyClient

                client = ProxyClient.from_settings(self.settings)
                if client is None:
                    self._send_json({"ok": False, "error": "模型不可用，请直接编辑文件名"}, 503)
                    return
                listing = "\n".join(
                    f"{i+1}. {it.get('source_file')} → {it.get('target_name')}"
                    for i, it in enumerate(current)
                )
                prompt = (
                    "下面是待上传文件的命名清单（序号. 原文件 → 目标名）。\n"
                    f"{listing}\n\n"
                    f"用户的修改意见：{instruction}\n\n"
                    "请解析出需要修改的条目，只输出 JSON，不要解释：\n"
                    '{"changes":[{"index":序号,"sku":"归属SKU或空","note":"改了什么"}]}\n'
                    "规则：\n"
                    "- 用户说「第N张」「第N个」「文件N」都指清单里的序号\n"
                    "- sku 只能是用户明确提到的 SKU，没提到就留空\n"
                    "- 只输出确实要改的条目"
                )
                resp = client.chat(
                    [{"role": "user", "content": prompt}],
                    temperature=0,
                    max_tokens=600,
                )
                raw = str((resp.get("choices") or [{}])[0].get("message", {}).get("content") or "")
                m = re.search(r"\{[\s\S]*\}", raw)
                if not m:
                    self._send_json({"ok": False, "error": "没能理解你的意思，换个说法或直接改文件名"}, 400)
                    return
                parsed = json.loads(m.group(0))
                changes = parsed.get("changes") or []
                if not changes:
                    self._send_json({"ok": False, "error": "没识别出要改哪一条"}, 400)
                    return
                self._send_json({"ok": True, "changes": changes, "raw": raw[:500]})
                return
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": f"解析失败：{type(exc).__name__}"}, 500)
                return

        if path == "/api/batch/archive":
            # 批次归档状态：云端连不到内网网盘，由数据组上传后手工标记；
            # 将来本机执行器上传完可直接调这个接口回写。
            user = self._require()
            if not user:
                return
            batch_id = str(body.get("batch_id") or "").strip()
            if self._stock_gate(batch_id):
                return
            status = str(body.get("status") or "").strip()
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            if not self.store.set_archive_status(
                batch_id,
                status,
                kdocs_status=str(body.get("kdocs_status") or ""),
                file_count=int(body.get("file_count") or 0),
                note=str(body.get("note") or ""),
                by=str(user.get("display_name") or user.get("username") or "")
                if isinstance(user, dict)
                else str(user),
            ):
                self._send_json({"ok": False, "error": "状态值不合法或未提供任何状态"}, 400)
                return
            self._send_json({
                "ok": True,
                "archive": self.store.archive_status(batch_id),
                "review": self.store.archive_review(batch_id),
            })
            return

        if path == "/api/operations/archive_review":
            user = self._require()
            if not user:
                return
            if str(user.get("role") or "") != "operations":
                self._send_json({"ok": False, "error": "只有运营岗位可以确认网盘资料"}, 403)
                return
            batch_id = str(body.get("batch_id") or "").strip()
            if self._stock_gate(batch_id):
                return
            decision = str(body.get("decision") or "").strip().lower()
            note = str(body.get("note") or "").strip()
            if not batch_id or decision not in {"approved", "needs_fix"}:
                self._send_json({"ok": False, "error": "请明确选择通过或需要整改"}, 400)
                return
            try:
                review = self.store.set_archive_review(
                    batch_id, decision, user["username"], note, user_id=user["id"],
                    todo_id=int(body.get("todo_id") or 0),
                )
            except (TypeError, ValueError) as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            self._send_json({"ok": True, "review": review})
            return

        if path == "/api/todo/reassign":
            # 人工改派岗位：开发拿不到的信息转给数据组，由数据在群里问供应商。
            # 改派后锁定 role，自算不会把人的决定冲掉。
            user = self._require()
            if not user:
                return
            todo_id = int(body.get("todo_id") or 0)
            role = str(body.get("role") or "").strip()
            note = str(body.get("note") or "").strip()
            todo = self.store.todo_by_id(todo_id)
            if not todo:
                self._send_json({"ok": False, "error": "待办不存在"}, 404)
                return
            if not self.store.reassign_todo(todo_id, role, by=str(user), note=note):
                self._send_json({"ok": False, "error": "岗位值不合法或改派失败"}, 400)
                return
            label = {"developer": "开发", "data": "数据", "operations": "运营"}.get(role, role)
            self._send_json({"ok": True, "role": role, "note": f"已转给{label}"})
            return

        if path == "/api/todo/push_groupmsg":
            # 把待办的草稿推成企微「群发任务」：员工在企微客户端点一次「发送」即进群。
            # 客户群没有程序直接发消息的接口（groupchat/send 404），这是唯一合规路径。
            user = self._require()
            if not user:
                return
            # body 已由 do_POST 开头的 _json_body 统一读取，这里直接用；
            # 再调 rfile.read 会二次阻塞。
            todo_id = int(body.get("todo_id") or 0)
            todo = self.store.todo_by_id(todo_id)
            if not todo:
                self._send_json({"ok": False, "error": "待办不存在"}, 404)
                return
            roomid = str(todo.get("roomid") or "")
            if self._stock_gate(str(todo.get("batch_id") or "")):
                return
            if not roomid:
                self._send_json({"ok": False, "error": "该待办没有关联的群，无法推送"}, 400)
                return
            content = str(todo.get("detail") or todo.get("title") or "").strip()[:1900]
            if not content:
                self._send_json({"ok": False, "error": "草稿内容为空"}, 400)
                return
            try:
                import os as _os

                from .wecom_outbound import WeComOutboundClient

                # 不走 load_settings()：它做完整配置校验，在请求路径上会拖慢接口。
                # 凭证路径直接从环境变量取，与自算进程一致。
                cred_path = _os.environ.get(
                    "AGENT_CREDENTIALS",
                    _os.path.join(_os.environ.get("AGENT_HOME", ""), "config/credentials.local.json"),
                )
                credentials = json.loads(Path(cred_path).read_text(encoding="utf-8"))
                client = WeComOutboundClient(credentials)
                sender = str(
                    (credentials.get("wecom_outbound") or {}).get("sender_userid") or "Memberdcc74"
                )
                result = client.push_group_message(
                    roomid=roomid, content=content, sender_userid=sender
                )
            except Exception as exc:  # noqa: BLE001
                self._send_json({"ok": False, "error": f"推送失败：{type(exc).__name__}: {exc}"}, 500)
                return
            self._send_json({
                "ok": True,
                "msgid": result.get("msgid"),
                "note": "已推送到企微群发，请在企微客户端点「发送」后消息才会进群",
            })
            return

        if path == "/api/batch/intake":
            user = self._require()
            if not user:
                return
            batch_id = str(body.get("batch_id") or "").strip()
            code = str(body.get("supplier_code") or "").strip()
            name = str(body.get("supplier_name") or "").strip()
            if not (batch_id and code and name):
                self._send_json({"ok": False, "error": "供应商缩写、中文全称、批次编号都不能为空"}, 400)
                return
            try:
                intake = self.store.save_batch_intake(
                    batch_id, code, name, user["display_name"],
                    str(body.get("note") or "数据员工在来源私聊确认"),
                )
                self.store.set_alias(code, name, source="developer", note="来源私聊确认")
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            try:
                (self.settings.data_home / "data" / ".regen_seq").unlink(missing_ok=True)
            except OSError:
                pass
            self.store.add_change(
                user_id=user["id"], feedback_id=None, kind="batch_intake",
                target=batch_id, field="供应商私聊信息", old_value="未确认",
                new_value=f"{code.upper()} / {name}", path="来源私聊",
            )
            self._send_json({"ok": True, "intake": intake, "regen_requested": True})
            return

        if path == "/api/batch/bind_group":
            user = self._require()
            if not user:
                return
            batch_id = str(body.get("batch_id") or "").strip()
            roomid = str(body.get("roomid") or body.get("room_id") or "").strip()
            if not batch_id or not roomid:
                self._send_json({"ok": False, "error": "批次和目标群都不能为空"}, 400)
                return
            group = self.store.group_by_roomid(roomid)
            if not group:
                self._send_json({"ok": False, "error": "只能选择已加入且已归档的群"}, 404)
                return
            count = self.store.bind_batch_group(batch_id, roomid)
            self.store.add_change(
                user_id=user["id"], feedback_id=None, kind="group_bind",
                target=batch_id, field="供应商群确认", old_value="候选群",
                new_value=str(group.get("group_name") or roomid)[:200], path=f"群={roomid}",
            )
            self._send_json({"ok": True, "batch_id": batch_id, "roomid": roomid, "group": group, "updated": count})
            return

        if path == "/api/batch/restore":
            # 已处理批次「还原」：放回批次工作流继续处理
            user = self._require()
            if not user:
                return
            if user["role"] not in ("admin", "data"):
                self._send_json({"ok": False, "error": "只有数据组或管理员可以还原"}, 403)
                return
            batch_id = str((body or {}).get("batch_id") or "").strip().upper()
            if self._stock_gate(batch_id):
                return
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            if not self.store.set_batch_status(batch_id, "active"):
                self._send_json({"ok": False, "error": f"批次 {batch_id} 不在批次档案里"}, 404)
                return
            # 打标记：还原过的批次不再出现在「已处理批次」，直到它重新有待办
            self.store.set_archived_flag(batch_id, "restored")
            try:
                self.store.add_change(
                    user["id"], None, kind="batch_restore", target=batch_id,
                    field="批次状态", old_value="已处理", new_value="已还原到批次工作流",
                    path="已处理批次页",
                )
            except Exception:
                pass
            self._send_json({"ok": True, "batch_id": batch_id, "status": "active"})
            return

        if path == "/api/batch/complete":
            # 数据组点「已完成」：确认这批资料收齐，进入「等待上传 → 运营审核」。
            # 注意这是 POST 接口（写状态），不能放在 do_GET 里，否则 404。
            user = self._require()
            if not user:
                return
            if user["role"] not in ("admin", "data"):
                self._send_json({"ok": False, "error": "只有数据组或管理员可以标记完成"}, 403)
                return
            batch_id = str((body or {}).get("batch_id") or "").strip().upper()
            if self._stock_gate(batch_id):
                return
            if not batch_id:
                self._send_json({"ok": False, "error": "缺少 batch_id"}, 400)
                return
            # 严苛执行（2026-11-13 用户要求）：待办没清完不能标完成。
            # 否则「已完成」变成随手点，规则等于没执行。
            blocking = [
                t for t in self.store.todos_for_batch(batch_id)
                if str(t.get("status") or "") == "open"
            ]
            if blocking:
                titles = "、".join(str(t.get("title") or "")[:20] for t in blocking[:3])
                more = f" 等 {len(blocking)} 条" if len(blocking) > 3 else ""
                self._send_json({
                    "ok": False,
                    "error": f"这个批次还有 {len(blocking)} 条未完成待办，不能标完成：{titles}{more}",
                    "blocking": [{"id": t.get("id"), "title": t.get("title")} for t in blocking],
                }, 409)
                return
            ok = self.store.set_batch_status(batch_id, "ready_for_upload")
            if not ok:
                self._send_json({"ok": False, "error": f"批次 {batch_id} 不在批次档案里"}, 404)
                return
            self._send_json({"ok": True, "batch_id": batch_id, "status": "ready_for_upload",
                             "message": "已标记完成，等待上传；归档后运营审核"})
            return

        if path == "/api/batch/distribution":
            # 资料整理群里没学到分销类型时，数据组手工补录（一部分销/二部分销）
            user = self._require()
            if not user:
                return
            if user["role"] not in ("admin", "data"):
                self._send_json({"ok": False, "error": "只有数据组或管理员可以补录"}, 403)
                return
            batch_id = str((body or {}).get("batch_id") or "").strip().upper()
            dist = str((body or {}).get("distribution") or "").strip()
            if not self.store.set_batch_distribution(batch_id, dist):
                self._send_json({"ok": False, "error": "参数不对：批次需存在，分销类型只能是「一部分销」或「二部分销」"}, 400)
                return
            self._send_json({"ok": True, "batch_id": batch_id, "distribution": dist})
            return

        if path == "/api/template/draft":
            user = self._require()
            if not user:
                return
            try:
                todo_id = int(body.get("todo_id") or 0)
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "待办编号不对"}, 400)
                return
            batch_id = str(body.get("batch_id") or "").strip()
            if self._stock_gate(batch_id):
                return
            roomid = str(body.get("roomid") or "").strip()
            target_type = str(body.get("target_type") or "supplier_group").strip()
            content = str(body.get("content") or "").strip()
            if not content or not batch_id:
                self._send_json({"ok": False, "error": "批次和模板内容不能为空"}, 400)
                return
            try:
                draft = self.store.set_template_draft(
                    todo_id, batch_id, roomid, target_type, content, user["display_name"]
                )
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            self.store.add_change(
                user_id=user["id"], feedback_id=None, kind="template",
                target=batch_id, field="模板修改", old_value="原模板",
                new_value=content[:300], path=target_type,
            )
            self._send_json({"ok": True, "draft": draft})
            return

        if path == "/api/template/copy":
            user = self._require()
            if not user:
                return
            raw_ids = body.get("todo_ids") or []
            if not isinstance(raw_ids, list):
                raw_ids = [raw_ids]
            try:
                todo_ids = [int(x) for x in raw_ids if int(x or 0) > 0]
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "待办编号不对"}, 400)
                return
            batch_id = str(body.get("batch_id") or "").strip()
            if self._stock_gate(batch_id):
                return
            roomid = str(body.get("roomid") or "").strip()
            target_type = str(body.get("target_type") or "supplier_group").strip()
            content = str(body.get("content") or "").strip()
            if not batch_id or not content:
                self._send_json({"ok": False, "error": "批次和模板内容不能为空"}, 400)
                return
            try:
                copy_id = self.store.record_template_copy(
                    todo_ids, batch_id, roomid, target_type, content, user["display_name"]
                )
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            self._send_json({"ok": True, "copy_id": copy_id, "message": "已记录复制版本，等待归档检测发送与回复"})
            return

        if path == "/api/operations/decision":
            user = self._require()
            if not user:
                return
            if str(user.get("role") or "") != "operations":
                self._send_json({"ok": False, "error": "只有运营岗位可以确认这个待办"}, 403)
                return
            batch_id = str(body.get("batch_id") or "").strip()
            if self.store.zero_stock_batch(batch_id):
                self._send_json({"ok": False, "error": "零库存批次请从「补货确认」登记补货计划"}, 409)
                return
            decision = str(body.get("decision") or "").strip().lower()
            if not batch_id or decision not in {"continue", "skip"}:
                self._send_json({"ok": False, "error": "请明确选择继续整理或不整理"}, 400)
                return
            try:
                todo_id = int(body.get("todo_id") or 0)
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "待办编号不对"}, 400)
                return
            if todo_id:
                todo = self.store.todo_by_id(todo_id)
                if not todo or todo["batch_id"] != batch_id or todo["role"] != "operations":
                    self._send_json({"ok": False, "error": "待办与该批次的运营决定不匹配"}, 400)
                    return
            try:
                result = self.store.set_operation_decision(
                    batch_id, decision, user["display_name"],
                    str(body.get("note") or ""),
                )
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            # 运营决定本身关闭唯一的运营待办；不整理时，Store 已将
            # 同批次开发/数据待办标记为 rejected，下一轮重算也会沿用。
            note = "运营确认继续整理" if decision == "continue" else "运营确认不整理，已停止该批次后续待办"
            if todo_id:
                self.store.set_todo_status(todo_id, "done", user["display_name"], note)
            self.store.add_change(
                user_id=user["id"], feedback_id=None, kind="operations_decision",
                target=batch_id, field="是否整理",
                old_value="待运营确认",
                new_value="继续整理" if decision == "continue" else "不整理",
                path="资料整理群",
            )
            self._send_json({"ok": True, "decision": result, "stopped": decision == "skip"})
            return

        if path == "/api/supplier/alias":
            # 数据组把开发答复的「缩写 → 中文全称」写进名单，下次同缩写直接查。
            user = self._require()
            if not user:
                return
            code = str(body.get("supplier_code") or "").strip()
            name = str(body.get("supplier_name") or "").strip()
            if not (code and name):
                self._send_json({"ok": False, "error": "缩写和名称都不能为空"}, 400)
                return
            try:
                self.store.set_alias(code, name, source="developer",
                                     note=str(body.get("note") or ""))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            # 别名是流程输入，不需要等新消息才生效。让下一轮 5 秒
            # regen 立即重算群匹配和模板，同时不发送任何消息。
            try:
                (self.settings.data_home / "data" / ".regen_seq").unlink(missing_ok=True)
            except OSError:
                pass
            self._send_json({"ok": True, "supplier_code": code.upper(),
                             "supplier_name": name, "regen_requested": True})
            return

        if path == "/api/todos/status":
            user = self._require()
            if not user:
                return
            if self._stock_todo_gate(int(body.get("id") or 0)):
                return
            ok = self.store.set_todo_status(
                int(body.get("id") or 0),
                str(body.get("status") or ""),
                user["display_name"],
                str(body.get("note") or ""),
            )
            self._send_json({"ok": ok})
            return

        if path.startswith("/api/todo/upload/"):
            # 「立即办理」弹窗里上传佐证文件：/api/todo/upload/<todo_id>/<filename>
            user = self._require()
            if not user:
                return
            parts = path.strip("/").split("/")
            if len(parts) < 4:
                self._send_json({"ok": False, "error": "路径不对"}, 400)
                return
            try:
                todo_id = int(parts[2])
            except ValueError:
                self._send_json({"ok": False, "error": "待办编号不对"}, 400)
                return
            if self._stock_todo_gate(todo_id):
                return
            filename = urllib.parse.unquote(parts[3]).replace("\\", "_").replace("/", "_")[:120]
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 20 * 1024 * 1024:
                self._send_json({"ok": False, "error": "文件大小需在 20MB 以内"}, 400)
                return
            data = self.rfile.read(length)
            # 存到 数据目录/media/todo_uploads/<todo_id>/ 下
            upload_dir = Path(self.settings.data_home) / "data" / "media" / "todo_uploads" / str(todo_id)
            upload_dir.mkdir(parents=True, exist_ok=True)
            save_path = upload_dir / filename
            save_path.write_bytes(data)

            # 记录改动留痕：上传佐证
            self.store.add_change(
                user_id=user["id"], feedback_id=None, kind="upload",
                target=f"待办 #{todo_id}", field="上传佐证",
                old_value="（无）", new_value=filename,
                path=str(save_path),
            )
            self._send_json({"ok": True, "name": filename, "path": str(save_path), "size": len(data)})
            return

        if path == "/api/todo/execute":
            # 「立即办理」：针对一条待办，和智能体多轮对话，拿到准确信息后自行改动。
            # 对话全程存库（execute_dialog），关闭弹窗再打开历史还在。
            user = self._require()
            if not user:
                return
            try:
                todo_id = int(body.get("todo_id") or 0)
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "待办编号不对"}, 400)
                return
            if self._stock_todo_gate(todo_id):
                return
            question = str(body.get("question") or "").strip()
            if not question:
                self._send_json({"ok": False, "error": "请输入内容"}, 400)
                return
            from . import team_actions

            # 历史以数据库为准（跨弹窗、跨刷新都在）
            history = [{"role": d["role"], "content": d["content"]} for d in self.store.dialog_for(todo_id)]
            self.store.add_dialog(todo_id, "user", question)
            raw, actions = self._execute_todo(user, todo_id, question, history)
            self.store.add_dialog(todo_id, "assistant", raw)
            results = team_actions.apply(self.store, user, 0, actions) if actions else []
            self._send_json({"ok": True, "answer": raw, "changes": results})
            return

        if path == "/api/group/update":
            # 人工修正群档案：自动识别猜错时用（识别结果是"VTFN"这种代码就是猜错了）
            user = self._require()
            if not user:
                return
            roomid = str(body.get("roomid") or "").strip()
            if not roomid:
                self._send_json({"ok": False, "error": "缺少群 ID"}, 400)
                return
            ok = self.store.update_group(
                roomid,
                group_name=body.get("group_name"),
                supplier_code=body.get("supplier_code"),
                supplier_name=body.get("supplier_name"),
            )
            if not ok:
                self._send_json({"ok": False, "error": "群档案不存在或未提交任何修改"}, 404)
                return
            self.store.add_change(
                user_id=user["id"], feedback_id=None, kind="group",
                target=f"群 {roomid[:12]}", field="群档案",
                old_value="自动识别", new_value="人工修正", path="供应商群列表",
            )
            self._send_json({"ok": True, "group": self.store.get_group(roomid)})
            return

        if path == "/api/todo/bind_group":
            # 供应商群指认：员工把没定位到的群绑给批次
            user = self._require()
            if not user:
                return
            try:
                tid = int(body.get("todo_id") or 0)
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "待办编号不对"}, 400)
                return
            group_name = str(body.get("group_name") or "").strip()
            room_id = str(body.get("room_id") or "").strip()
            batch_id = str(body.get("batch_id") or "").strip()
            if not group_name:
                self._send_json({"ok": False, "error": "群名称必填"}, 400)
                return
            record = f"已指认群：{group_name}" + (f"（{room_id}）" if room_id else "")
            note = f"[{user['display_name']} {time.strftime('%m-%d %H:%M')}] {record}"
            self.store.set_todo_status(tid, "done", user["display_name"], note[:500])
            self.store.add_change(
                user_id=user["id"], feedback_id=None, kind="group_bind",
                target=batch_id or f"待办 #{tid}", field="供应商群指认",
                old_value="未定位", new_value=record[:200],
                path=f"群={group_name}",
            )
            self._send_json({"ok": True})
            return

        if path.startswith("/api/acceptances/"):
            # 验收决定：/api/acceptances/<id>/approve 或 /reject
            user = self._require()
            if not user:
                return
            parts = path.strip("/").split("/")
            if len(parts) < 4 or parts[-1] not in ("approve", "reject"):
                self._send_json({"ok": False, "error": "路径不对"}, 400)
                return
            try:
                aid = int(parts[2])
            except ValueError:
                self._send_json({"ok": False, "error": "编号不对"}, 400)
                return
            status = "approved" if parts[-1] == "approve" else "rejected"
            note = str(body.get("note") or "")
            ok = self.store.decide_acceptance(aid, status, user["display_name"], note)
            if ok:
                self.store.add_change(
                    user_id=user["id"], feedback_id=None, kind="acceptance",
                    target=f"验收项 #{aid}", field="AI 产出验收",
                    old_value="待验收",
                    new_value="已通过" if status == "approved" else "已打回",
                    path=note[:100] or "验收工作台",
                )
            self._send_json({"ok": ok})
            return

        if path == "/api/netdisk/session":
            # 员工提供自己的网盘账号密码（只在需要上传时弹出）。
            # 凭据只存内存、30 分钟过期、不落盘；执行器轮询领取后即焚。
            user = self._require()
            if not user:
                return
            username = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            if not username or not password:
                self._send_json({"ok": False, "error": "请输入网盘账号和密码"}, 400)
                return
            _netdisk_sessions[user["id"]] = {
                "username": username,
                "password": password,
                "display_name": user["display_name"],
                "expires": time.time() + 1800,
            }
            self._send_json({"ok": True, "message": "网盘账号已登记（30 分钟内有效），归档将在下一次执行时使用你的账号"})
            return

        if path == "/api/netdisk/session/status":
            user = self._require()
            if not user:
                return
            sess = _netdisk_sessions.get(user["id"])
            if sess and sess["expires"] > time.time():
                self._send_json({"ok": True, "active": True, "username": sess["username"],
                                 "remaining_min": int((sess["expires"] - time.time()) / 60)})
            else:
                _netdisk_sessions.pop(user["id"], None)
                self._send_json({"ok": True, "active": False})
            return

        if path == "/api/agent/poll":
            # 执行器轮询：领取网盘归档任务 + 员工登记的网盘凭据（一次性，领取即焚）
            worker = _require_worker(self)
            if not worker:
                return
            # 清理过期会话
            now_ts = time.time()
            for uid in [k for k, v in _netdisk_sessions.items() if v["expires"] < now_ts]:
                _netdisk_sessions.pop(uid, None)
            if not _netdisk_sessions:
                self._send_json({"ok": True, "tasks": []})
                return
            # 找网盘归档类 open 待办
            candidates = [t for t in self.store.todos_for(None, "open")
                          if any(k in str(t.get("title") or "") for k in ("网盘上传", "网盘权限", "Ota 草稿"))
                          and not self.store.zero_stock_blocked(str(t.get("batch_id") or ""))]
            if not candidates:
                self._send_json({"ok": True, "tasks": []})
                return
            tasks = []
            for uid, sess in list(_netdisk_sessions.items()):
                creds = {"username": sess["username"], "password": sess["password"],
                         "by": sess["display_name"]}
                _netdisk_sessions.pop(uid, None)  # 领取即焚
                tasks.append({
                    "todo": candidates[0],
                    "netdisk_credentials": creds,
                })
            self._send_json({"ok": True, "tasks": tasks})
            return

        if path == "/api/agent/report":
            # 执行器上报的批次验收数据：kind=netdisk_batch_acceptance, batches=[{batch_id, sku_count, file_count, issues}]
            if str(body.get("kind") or "") == "netdisk_batch_acceptance":
                if not _require_worker(self):
                    return
                for batch in body.get("batches") or []:
                    if isinstance(batch, dict) and self._stock_gate(str(batch.get("batch_id") or "")):
                        return
                for b in body.get("batches") or []:
                    if not isinstance(b, dict) or not b.get("batch_id"):
                        continue
                    self.store.add_acceptance(
                        kind="netdisk_archive",
                        batch_id=str(b.get("batch_id")),
                        summary=f"网盘归档：{b.get('sku_count') or 0} 个 SKU / {b.get('file_count') or 0} 个文件"
                                + (f"，{len(b.get('issues') or [])} 个问题文件" if b.get("issues") else "，无问题文件"),
                        detail_json=json.dumps(b, ensure_ascii=False)[:7000],
                    )
                self._send_json({"ok": True})
                return
            # 网盘执行器回报：把网盘归档相关待办标记完成并留痕
            user = self._require()
            if not user:
                return
            kind = str(body.get("kind") or "")
            todo_title = str(body.get("todo_title") or "网盘上传待确认")
            summary = str(body.get("summary") or "")[:500]
            # 找到该用户名下标题匹配的 open 待办
            target = None
            for t in self.store.todos_for(None, "open"):
                if todo_title in str(t.get("title") or ""):
                    target = t
                    break
            if target is None:
                self._send_json({"ok": True, "matched": False, "message": "没有匹配的待办，仅记录改动"})
                return
            if self._stock_gate(str(target.get("batch_id") or "")):
                return
            note_before = str(target.get("note") or "")
            new_note = (note_before + "\n" if note_before else "") + f"[执行器 {time.strftime('%m-%d %H:%M')}] {summary}"
            self.store.set_todo_note(target["id"], new_note[:2000])
            self.store.set_todo_status(target["id"], "done", user["display_name"], new_note[:500])
            self.store.add_change(
                user_id=user["id"], feedback_id=None, kind="upload",
                target=f"{target.get('batch_id') or ''} {target.get('title') or ''}".strip()[:120],
                field="网盘归档执行" if kind.startswith("netdisk_upload") else "网盘归档校验",
                old_value="待执行", new_value=summary[:200],
                path=f"待办 #{target['id']}",
            )
            self._send_json({"ok": True, "matched": True, "todo_id": target["id"]})
            return

        if path.startswith("/api/admin/users/"):
            user = self._require("admin")
            if not user:
                return
            parts = path.strip("/").split("/")
            if len(parts) >= 4 and parts[-1] in ("approve", "reject"):
                try:
                    uid = int(parts[3])
                except (IndexError, ValueError):
                    self._send_json({"ok": False, "error": "用户编号不对"}, 400)
                    return
                status = "active" if parts[-1] == "approve" else "rejected"
                ok = self.store.set_user_status(uid, status, user["display_name"])
                self._send_json({"ok": ok})
                return

        if path == "/api/feedback/ask":
            user = self._require()
            if not user:
                return
            question = str(body.get("question") or "").strip()
            if not question:
                self._send_json({"ok": False, "error": "请输入内容"}, 400)
                return
            raw = self._answer(user, question)

            # 模型若给出 <action>，在这里执行并留痕；正文去掉动作块再展示
            from . import team_actions

            answer, actions = team_actions.parse(raw)
            fid = self.store.add_feedback(user["id"], user["role"], question, answer)
            results = team_actions.apply(self.store, user, fid, actions) if actions else []
            self._send_json({"ok": True, "feedback_id": fid, "answer": answer, "changes": results})
            return

        if path == "/api/suggestions":
            user = self._require()
            if not user:
                return
            title = str(body.get("title") or "").strip()
            if not title:
                self._send_json({"ok": False, "error": "请写明建议改什么"}, 400)
                return
            sid = self.store.add_suggestion(
                user["id"], user["role"], title,
                str(body.get("detail") or ""), str(body.get("target") or ""),
            )
            self._send_json({"ok": True, "id": sid, "message": "建议已提交，等管理员决定"})
            return

        if path.startswith("/api/admin/suggestions/"):
            user = self._require("admin")
            if not user:
                return
            parts = path.strip("/").split("/")
            if len(parts) >= 5 and parts[-1] in ("approve", "reject"):
                try:
                    sid = int(parts[3])
                except ValueError:
                    self._send_json({"ok": False, "error": "建议编号不对"}, 400)
                    return
                status = "approved" if parts[-1] == "approve" else "rejected"
                note = str(body.get("note") or "")
                row = self.store.decide_suggestion(sid, status, user["display_name"], note)
                if not row:
                    self._send_json({"ok": False, "error": "找不到该建议"}, 404)
                    return
                # 决策也记一条改动，便于回溯
                self.store.add_change(
                    user_id=user["id"], feedback_id=None, kind="rule",
                    target=row.get("title") or "", field="规则建议决定",
                    old_value="待决定",
                    new_value="已批准" if status == "approved" else "已驳回",
                    path=f"规则建议 #{sid}（{row.get('display_name') or '提建议的人'}提）",
                )
                self._send_json({"ok": True})
                return

        if path == "/api/admin/import_todos":
            # 一次性导入：把整理流程算出的待办搬到云端
            user = self._require("admin")
            if not user:
                return
            items = body.get("items") or []
            if not isinstance(items, list) or not items:
                self._send_json({"ok": False, "error": "没有要导入的数据"}, 400)
                return
            count = self.store.replace_todos(items)
            self._send_json({"ok": True, "imported": count})
            return

        self.send_error(404, "not found")

    # ---------- 智能体 ----------

    def _answer(self, user: dict[str, Any], question: str) -> str:
        """反馈窗口：带着当前岗位的待办上下文去问模型。"""
        try:
            from .config import load_settings
            from .llm_client import chat_once

            settings = load_settings(review_only=True)
            all_todos = self.store.todos_for(user["role"] if user["role"] != "admin" else None, "open")
            total = len(all_todos)
            shown = all_todos[:30]
            # 带上待办编号，模型才能构造动作；不带编号它只能猜，容易改错
            body = "\n".join(f"- #{t['id']} [{t['batch_id']}] {t['title']}" for t in shown)
            if total > len(shown):
                body += f"\n（共 {total} 条，上面只列了前 {len(shown)} 条）"
            summary = body or "（暂无待办）"
            messages = [
                {
                    "role": "system",
                    "content": (
                        "你是资料整理系统的助手，服务公司内部的开发、运营、数据三类岗位。\n"
                        f"当前用户：{user['display_name']}（{ROLE_LABELS.get(user['role'], user['role'])}）。\n"
                        "回答要具体、可执行，说清依据。涉及改规则或改数据时，明确说明会改哪里、改成什么。\n"
                        f"该岗位待办总数：{total} 条。明细（可能只列一部分）：\n{summary}\n"
                        "回答数量问题时以「待办总数」为准，不要数明细条数。\n"
                        "明细里每个 # 后面的数字就是待办编号（例如 #12 表示编号 12）。\n"
                        "如果你判断需要改动待办（例如用户明确要求标记完成、改归属、加备注），"
                        "在回答最后单独输出一行动作，格式严格如下，不要放进代码块：\n"
                        '<action>{"op":"set_todo_status","id":待办编号,"status":"done"}</action>\n'
                        "可用的 op：set_todo_status（status 取 open/done/rejected）、"
                        "set_todo_role（role 取 developer/operations/data）、set_todo_note（note 文本）。\n"
                        "一次最多输出 5 个动作；不确定就先不改，只在正文说明建议。\n"
                        "重要：规则类改动（比如「某类事项应该归给谁」「哪些要删掉」「加一条判断条件」）"
                        "你没有权限直接改，只在正文说明建议，并提示用户到「规则建议」里提交，由管理员决定。"
                    ),
                },
                {"role": "user", "content": question},
            ]
            return chat_once(settings, messages, max_tokens=1500) or "（智能体暂时没有返回内容）"
        except Exception as exc:  # noqa: BLE001
            return f"（智能体暂时不可用：{exc}）"

    def _execute_todo(self, user: dict[str, Any], todo_id: int, question: str, history: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        """「立即办理」：针对单条待办多轮对话，收集准确信息后自行改动。

        返回 (回答正文, 动作列表)。动作由服务端解析执行，改动明细返回给前端展示。
        """
        from . import team_actions
        from .config import load_settings
        from .llm_client import chat_once

        # 取这条待办
        todo = None
        for t in self.store.todos_for(user["role"] if user["role"] != "admin" else None, "all"):
            if t["id"] == todo_id:
                todo = t
                break
        if todo is None:
            return "找不到这条待办，它可能已经处理过了。", []

        settings = load_settings(review_only=True)

        # 待办完整上下文：标题、说明、批次、SKU、当前备注
        todo_ctx = (
            f"待办编号：#{todo['id']}\n"
            f"标题：{todo['title']}\n"
            f"说明：{todo.get('detail') or '（无）'}\n"
            f"批次：{todo.get('batch_id') or '（无）'}\n"
            f"SKU：{todo.get('sku') or '（无）'}\n"
            f"当前备注：{todo.get('note') or '（无）'}\n"
            f"当前状态：{todo.get('status') or 'open'}"
        )

        # 自动检索聊天记录：用批次号、SKU、标题关键词，把群聊里可能已有的答案带进上下文
        chat_ctx = ""
        try:
            from .team_messages import recent_messages

            keywords = []
            if todo.get("sku"):
                keywords.append(str(todo["sku"]))
            if todo.get("batch_id"):
                keywords.append(str(todo["batch_id"]))
            for word in re.findall(r"[\u4e00-\u9fa5]{2,}", todo.get("title") or "")[:4]:
                keywords.append(word)
            all_msgs = recent_messages(settings.db_path, limit=300)
            scored = []
            for m in all_msgs:
                text = m.get("text") or ""
                if not text:
                    continue
                score = 0
                for kw in keywords:
                    if kw and kw in text:
                        score += 3
                if score <= 0:
                    continue  # 必须至少命中一个 SKU/批次词，纯「库存」关键词不进上下文
                # 相关字段词加权排序
                for k in ("库存", "补货", "数量", "到货", "重量", "净重", "毛重", "账号", "尺寸", "全称"):
                    if k in text:
                        score += 1
                scored.append((score, m))
            scored.sort(key=lambda x: (-x[0], x[1].get("msgid") or ""))
            if scored:
                lines = []
                for _, m in scored[:8]:
                    att = m.get("attachments") or []
                    att_info = f"（附件：{'、'.join(a.get('name') or a.get('label') or '' for a in att)}）" if att else ""
                    lines.append(f"[{m['time']}] {m['from']}：{(m['text'] or '（无文字）')[:120]}{att_info}")
                chat_ctx = (
                    "\n\n以下是主群里与这条待办相关的最近聊天记录（可能已有答案，优先从里面找）：\n" +
                    "\n".join(lines)
                )
        except Exception:
            chat_ctx = ""  # 检索失败不影响办理流程

        system = (
            "你是资料整理系统的「立即办理」助手，正在帮一位员工处理一条具体待办。\n"
            f"当前用户：{user['display_name']}（{ROLE_LABELS.get(user['role'], user['role'])}）。\n\n"
            "这条待办：\n" + todo_ctx + "\n" + chat_ctx + "\n\n"
            "你的任务：帮用户完成这条待办。\n"
            "1. 如果上面的聊天记录里已经有答案（例如供应商报过库存、说过账号），直接引用并使用，"
            "注明出处（谁、什么时间说的），然后用动作写回系统。\n"
            "2. 如果聊天里没有或信息不明确，再向用户提问补充。用户每提供一条信息，判断是否已经足够。\n"
            "3. 有文件附件的相关消息也列出来了，可以作为佐证记入。\n\n"
            "信息收齐后，用动作把结果写回系统，动作格式严格如下，单独输出在回答最后，不要放进代码块：\n"
            '<action>{"op":"update_todo","id":' + str(todo_id) + ',"detail":"补充后的完整说明"}</action>\n'
            '<action>{"op":"set_todo_status","id":' + str(todo_id) + ',"status":"done"}</action>\n\n'
            "可用的 op：\n"
            "- set_todo_status：status 取 done（已完成）/ rejected（有问题）/ open\n"
            "- update_todo：detail 是补充后的完整说明文字，把准确的数值、来源（谁在何时说的）写进去\n"
            "- set_todo_note：note 是备注\n"
            "- add_upload：记录一次上传/佐证，name 文件名、path 存放路径、content 内容描述\n"
            "一次最多 5 个动作。信息还没齐就继续问，不要急着标完成。\n"
            "信息不齐就贸然标完成是错误的，会误导后续流程。"
        )

        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for h in history[-40:]:
            role = h.get("role") or ""
            content = str(h.get("content") or "")
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": question})

        try:
            raw = chat_once(settings, messages, max_tokens=1500) or "（智能体暂时没有返回内容）"
        except Exception as exc:  # noqa: BLE001
            return f"（智能体暂时不可用：{exc}）", []

        answer, actions = team_actions.parse(raw)
        return answer, actions


def run(settings: Settings, port: int = 8790, host: str = "0.0.0.0", open_browser: bool = False, *, handler_class: type[TeamHandler] = TeamHandler) -> None:
    frontend = Path(__file__).resolve().parents[1] / "frontend_team"
    if not frontend.exists():
        raise FileNotFoundError(f"frontend_team not found: {frontend}")

    db_path = settings.data_home / "data" / "team.db"
    store = Store(db_path)

    admin_user = os.environ.get("TEAM_ADMIN_USER", "admin")
    admin_pass = os.environ.get("TEAM_ADMIN_PASS", "")
    if admin_pass and store.ensure_admin(admin_user, admin_pass):
        print(f"已创建管理员账号：{admin_user}", flush=True)

    handler_class.store = store
    handler_class.frontend = frontend
    handler_class.settings = settings

    server = ThreadingHTTPServer((host, int(port)), handler_class)
    url = f"http://127.0.0.1:{int(port)}/"
    print(json.dumps({"url": url, "db": str(db_path), "mode": "team_app"}, ensure_ascii=False, indent=2), flush=True)
    server.serve_forever()
