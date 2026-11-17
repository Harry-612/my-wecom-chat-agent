from __future__ import annotations

"""Local workbench server.

Serves the static frontend and a small JSON API:

* ``GET  /api/health``
* ``GET  /api/run``          current ``sop_run.json`` (or ``latest.json.sop_run``)
* ``GET  /api/gates``        gate list from SQLite
* ``POST /api/gates/{id}/decision``  body ``{"decision":"approved|rejected","note":"..."}``
* ``GET  /api/media?path=...``       whitelisted media/report file

No external web framework is required.
"""

import json
import mimetypes
import urllib.parse
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .config import Settings
from .sop_engine import list_gates, resolve_gate


class WorkbenchHandler(SimpleHTTPRequestHandler):
    settings: Settings
    frontend_dir: Path
    # Shared with background_sync so /api/sync/status can report progress.
    sync_state: dict = {}

    def __init__(self, *args: Any, directory: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(self.frontend_dir), **kwargs)

    def end_headers(self) -> None:
        # The workbench and its API must never be served from a stale cache,
        # otherwise a decision made in one session silently reverts.
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        super().end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        # Keep the console readable; errors still surface through responses.
        return

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _run_payload(self) -> dict[str, Any] | None:
        run_path = self.settings.reports_dir / "sop_run.json"
        if run_path.exists():
            try:
                return json.loads(run_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return None
        latest_path = self.settings.reports_dir / "latest.json"
        if latest_path.exists():
            try:
                latest = json.loads(latest_path.read_text(encoding="utf-8"))
                return latest.get("sop_run")
            except json.JSONDecodeError:
                return None
        return None

    def _gates(self, status: str) -> list[dict[str, Any]]:
        """Merge gates from the run file with decisions stored in SQLite.

        A report-only package has no ``archive.db``; the run file is then the
        only source of gates.  When the database exists, its status/resolution
        wins, so a decision made in the workbench survives a re-run.
        """
        merged: dict[str, dict[str, Any]] = {}
        for item in (self._run_payload() or {}).get("gates") or []:
            gate_id = str(item.get("gate_id") or "")
            if gate_id:
                merged[gate_id] = dict(item)
        try:
            for item in list_gates(self.settings, "all"):
                gate_id = str(item.get("gate_id") or "")
                if not gate_id:
                    continue
                base = merged.get(gate_id, {})
                base.update({k: v for k, v in item.items() if v is not None})
                merged[gate_id] = base
        except Exception:
            # No database in this package; the run file alone is fine.
            pass
        result = list(merged.values())
        if status and status != "all":
            result = [item for item in result if str(item.get("status") or "pending") == status]
        result.sort(key=lambda item: (int(item.get("step") or 0), str(item.get("batch_id") or ""), str(item.get("title") or "")))
        return result

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/health":
            run_path = self.settings.reports_dir / "sop_run.json"
            self._send_json({
                "ok": True,
                "run_exists": run_path.exists(),
                "run_path": str(run_path),
                "frontend": str(self.frontend_dir),
                "db_present": self.settings.db_path.exists(),
            })
            return
        if path == "/api/sync/status":
            self._send_json(dict(WorkbenchHandler.sync_state))
            return
        if path == "/api/netdisk/status":
            from . import netdisk_job

            payload = netdisk_job.snapshot()
            run_path = self.settings.reports_dir / "sop_run.json"
            try:
                run = json.loads(run_path.read_text(encoding="utf-8"))
                manifest = (run.get("netdisk") or {}).get("manifest") or []
                payload["planned"] = len(manifest)
                payload["accessible"] = (run.get("netdisk") or {}).get("accessible")
            except (OSError, ValueError):
                payload["planned"] = 0
            self._send_json(payload)
            return
        if path == "/api/run":
            payload = self._run_payload()
            if payload is None:
                self._send_json({"error": "sop_run.json not found; run `run.ps1 run` first"}, 404)
            else:
                self._send_json(payload)
            return
        if path == "/api/gates":
            query = urllib.parse.parse_qs(parsed.query)
            status = (query.get("status") or ["all"])[0]
            self._send_json(self._gates(status))
            return
        if path == "/api/summary":
            payload = self._run_payload()
            self._send_json((payload or {}).get("summary") or {})
            return
        if path == "/api/requests":
            query = urllib.parse.parse_qs(parsed.query)
            status = (query.get("status") or ["all"])[0]
            self._send_json(self._requests(status))
            return
        if path == "/api/drafts":
            query = urllib.parse.parse_qs(parsed.query)
            status = (query.get("status") or ["all"])[0]
            self._send_json(self._drafts(status))
            return
        if path.startswith("/report/batch/") and path.endswith(".xlsx"):
            # One workbook per batch: the operator asked for each batch's own
            # chat log instead of a single全量 export.
            batch_id = urllib.parse.unquote(path[len("/report/batch/"): -len(".xlsx")]).strip("/")
            if not batch_id or "/" in batch_id or "\\" in batch_id or ".." in batch_id:
                self._send_json({"error": "bad batch id"}, 400)
                return
            data = self._batch_messages_xlsx(batch_id)
            if data is None:
                self._send_json({"error": f"批次不存在: {batch_id}"}, 404)
                return
            filename = f"{batch_id}-聊天记录.xlsx"
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{urllib.parse.quote(filename)}")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.end_headers()
            self.wfile.write(data)
            return
        if path.startswith("/report/"):
            # Generated reports live outside the frontend root, so a relative
            # ../reports/ link 404s through this server. Serve them from an
            # explicit allowlist instead.
            name = urllib.parse.unquote(path[len("/report/"):]).strip("/")
            if name == "13steps":
                name = "sop_run.html"
            if not name or "/" in name or "\\" in name or ".." in name:
                self._send_json({"error": "bad report name"}, 400)
                return
            allowed = {
                "sop_run.html", "sop_run.md", "sop_run.xlsx",
                "conversations.xlsx", "conversations.html",
                "all_messages.xlsx", "all_messages.html",
                "latest.json", "gates.json", "ota_draft.xlsx",
            }
            if name not in allowed:
                self._send_json({"error": "report not allowed"}, 403)
                return
            target = self.settings.reports_dir / name
            if not target.exists():
                self._send_json({"error": f"{name} 还没生成，请先同步数据"}, 404)
                return
            data = target.read_bytes()
            content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if content_type.startswith("text/") or name.endswith(".json"):
                content_type = f"{content_type}; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Cache", "no-store")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            if not content_type.startswith("text/html"):
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/media":
            query = urllib.parse.parse_qs(parsed.query)
            raw = (query.get("path") or [""])[0]
            self._serve_local_file(raw)
            return
        super().do_GET()

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/gate/ask":
            # Review notes become a conversation: the operator asks "what
            # should I ask the supplier?" and the model answers from this
            # item's own evidence.
            length = int(self.headers.get("Content-Length") or 0)
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except (ValueError, UnicodeDecodeError):
                self._send_json({"ok": False, "error": "请求格式错误"}, 400)
                return
            gate_id = str(payload.get("gate_id") or "")
            question = str(payload.get("question") or "").strip()
            if not gate_id or not question:
                self._send_json({"ok": False, "error": "缺少 gate_id 或 question"}, 400)
                return
            answer = self._ask_about_gate(gate_id, question)
            if answer is None:
                self._send_json({"ok": False, "error": "当前无法调用智能体（未配置云端模型代理）"}, 503)
                return
            self._send_json({"ok": True, "answer": answer, "images": len(self._last_images)})
            return
        if path == "/api/netdisk/apply":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            except ValueError:
                body = {}
            if not body.get("confirm"):
                # 写网盘是外部动作，必须带明确确认。
                self._send_json({"ok": False, "error": "需要确认后才写入网盘"}, 400)
                return
            from . import netdisk_job

            started, message = netdisk_job.start_apply(self.settings)
            self._send_json({"ok": True, "started": started, "message": message, "state": netdisk_job.snapshot()})
            return
        if path == "/api/refresh":
            # "Refresh" in the UI means: pull the newest archive from the
            # cloud, rebuild the reports, then let the page re-read them.
            from .background_sync import start_sync

            started, message = start_sync(self.settings)
            self._send_json({"ok": True, "started": started, "state": dict(WorkbenchHandler.sync_state), "message": message})
            return
        if path.startswith("/api/drafts/") and path.endswith("/send"):
            draft_id = urllib.parse.unquote(path[len("/api/drafts/"): -len("/send")]).strip("/")
            from .orchestrate import connect_drafts, send_confirmed_draft

            try:
                credentials = self.settings.credentials
            except Exception:
                credentials = {}
            try:
                result = send_confirmed_draft(connect_drafts(self.settings.db_path), draft_id, credentials=credentials, human_confirmed=True)
            except Exception as exc:
                self._send_json({"ok": False, "error": f"发送失败: {exc}"}, 500)
                return
            if not result.get("ok"):
                self._send_json(result, 400)
                return
            self._send_json(result)
            return
        if path.startswith("/api/requests/") and path.endswith("/answer"):
            request_id = urllib.parse.unquote(path[len("/api/requests/"): -len("/answer")]).strip("/")
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except (ValueError, UnicodeDecodeError):
                self._send_json({"error": "invalid JSON"}, 400)
                return
            answer = str(body.get("answer") or "").strip()
            if not answer:
                self._send_json({"error": "answer is required"}, 400)
                return
            from .requests import answer_request, connect_requests

            try:
                updated = answer_request(connect_requests(self.settings.db_path), request_id, answer, str(body.get("answered_by") or ""))
            except Exception as exc:
                self._send_json({"error": f"写入答复失败: {exc}"}, 500)
                return
            if updated is None:
                self._send_json({"error": f"request not found: {request_id}"}, 404)
                return
            self._send_json(updated)
            return
        if path.startswith("/api/gates/") and path.endswith("/decision"):
            gate_id = urllib.parse.unquote(path[len("/api/gates/"): -len("/decision")]).strip("/")
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except (ValueError, UnicodeDecodeError):
                self._send_json({"error": "invalid JSON"}, 400)
                return
            decision = str(body.get("decision") or "")
            status = {"approved": "approved", "rejected": "rejected"}.get(decision)
            if not status:
                self._send_json({"error": "decision must be approved or rejected"}, 400)
                return
            try:
                updated = resolve_gate(self.settings, gate_id, status, str(body.get("note") or ""))
            except KeyError:
                # A report-only package has no seeded database. Create it from
                # the run file, then apply the decision.
                if self._seed_gates():
                    try:
                        updated = resolve_gate(self.settings, gate_id, status, str(body.get("note") or ""))
                    except KeyError:
                        self._send_json({"error": f"gate not found: {gate_id}"}, 404)
                        return
                else:
                    self._send_json({"error": f"gate not found: {gate_id}"}, 404)
                    return
            except Exception as exc:
                self._send_json({"error": f"写入审核结果失败: {exc}"}, 500)
                return
            self._send_json(updated)
            return
        self._send_json({"error": "not found"}, 404)

    def _requests(self, status: str) -> list[dict[str, Any]]:
        """Requests from the run file merged with answers stored in SQLite."""
        from .requests import connect_requests, list_requests

        merged: dict[str, dict[str, Any]] = {}
        for item in (self._run_payload() or {}).get("requests") or []:
            rid = str(item.get("request_id") or "")
            if rid:
                merged[rid] = dict(item)
        try:
            for item in list_requests(connect_requests(self.settings.db_path), "all"):
                rid = str(item.get("request_id") or "")
                if not rid:
                    continue
                base = merged.get(rid, {})
                base.update({k: v for k, v in item.items() if v not in (None, "")})
                merged[rid] = base
        except Exception:
            pass
        result = list(merged.values())
        if status and status != "all":
            result = [item for item in result if str(item.get("status") or "open") == status]
        result.sort(key=lambda item: (int(item.get("step") or 0), str(item.get("batch_id") or ""), str(item.get("title") or "")))
        return result

    def _drafts(self, status: str) -> list[dict[str, Any]]:
        from .orchestrate import connect_drafts, list_drafts

        try:
            return list_drafts(connect_drafts(self.settings.db_path), status)
        except Exception:
            return []

    def _ask_about_gate(self, gate_id: str, question: str) -> str | None:
        """Answer an operator question about one audit item, using its evidence."""
        from .llm_proxy import ProxyClient

        payload = self._run_payload() or {}
        gate = next((item for item in payload.get("gates") or [] if str(item.get("gate_id")) == gate_id), None)
        if gate is None:
            return None
        client = ProxyClient.from_settings(self.settings)
        if client is None:
            return None
        evidence_lines = []
        for item in (gate.get("evidence") or [])[:6]:
            if isinstance(item, dict):
                evidence_lines.append(
                    f"[{item.get('time') or ''}] {item.get('sender') or ''}: {str(item.get('text') or '')[:300]}"
                )
            else:
                evidence_lines.append(str(item)[:300])
        system = (
            "你是企业微信供应商资料整理的审核助手，正在协助员工处理一条审核事项。\n"
            "只依据给出的信息回答，不要编造供应商没说过的话；信息不足时明确说「现有会话里没有这条信息」。\n"
            "回答要具体、可直接使用：如果员工要发给供应商的问题，给出可以复制的中文问句；"
            "如果判断能否通过，说明依据和还需要补什么。控制在 200 字以内。"
        )
        user = (
            f"审核事项：{gate.get('title') or ''}\n"
            f"事项说明：{gate.get('detail') or ''}\n"
            f"此前判断：{gate.get('ai_judgement') or '（无）'}\n"
            f"待补内容：{gate.get('ai_missing') or '（无）'}\n"
            f"涉及 SKU：{gate.get('sku') or '（未指定）'}\n"
            f"相关消息：\n" + ("\n".join(evidence_lines) if evidence_lines else "（无）") + "\n\n"
            f"员工的问题：{question}"
        )
        # Attach the item's own images so the multimodal model can look at the
        # actual photo/screenshot instead of guessing from text.
        images = self._gate_images(payload, gate)
        self._last_images = images
        if images:
            user += (
                f"\n\n（已附上该 SKU 的 {len(images)} 张图片，请先说明图片里看到的内容——"
                "是什么产品、什么颜色、有没有尺寸或文字标注——再结合这些内容回答上面的问题。）"
            )
        user_content: Any = user
        if images:
            try:
                from .vision import image_data_uri

                parts: list[dict[str, Any]] = [{"type": "text", "text": user}]
                for image_path in images:
                    parts.append({"type": "image_url", "image_url": {"url": image_data_uri(image_path)}})
                user_content = parts
            except Exception:
                user_content = user
        try:
            response = client.chat(
                [{"role": "system", "content": system}, {"role": "user", "content": user_content}],
                temperature=0.2,
                max_tokens=2000,
                vision=bool(images),
            )
        except Exception as exc:
            return f"智能体暂时不可用：{exc}"
        choices = response.get("choices") or []
        content = str((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
        return content or "智能体没有返回内容，请稍后再试。"

    def _gate_images(self, payload: dict, gate: dict, limit: int = 2) -> list[Path]:
        """Local image files that belong to this audit item."""
        batch = next(
            (item for item in payload.get("batches") or [] if item.get("batch_id") == gate.get("batch_id")),
            None,
        )
        if not batch:
            return []
        target_sku = str(gate.get("sku") or "")
        skus = [item for item in batch.get("skus") or [] if not target_sku or item.get("sku") == target_sku]
        found: list[Path] = []
        for sku in skus:
            for media in sku.get("media") or []:
                if str(media.get("media_type") or "") != "image":
                    continue
                if media.get("exists") is False:
                    continue
                path = Path(str(media.get("file_path") or ""))
                if path.is_file():
                    found.append(path)
                if len(found) >= limit:
                    return found
        return found

    def _batch_messages_xlsx(self, batch_id: str) -> bytes | None:
        """Build an in-memory workbook with one batch's chat messages."""
        import io

        from openpyxl import Workbook

        payload = self._run_payload() or {}
        batch = next((item for item in payload.get("batches") or [] if str(item.get("batch_id")) == batch_id), None)
        if batch is None:
            return None
        messages = batch.get("messages") or []
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "聊天记录"
        sheet.append(["序号", "时间", "发送人", "身份", "会话", "消息内容", "附件数"])
        for index, message in enumerate(messages, 1):
            sheet.append([
                index,
                str(message.get("time") or "").replace("T", " ")[:19],
                message.get("sender") or "",
                {"supplier": "供应商", "company_employee": "员工"}.get(str(message.get("role") or ""), message.get("role") or ""),
                message.get("conversation") or "",
                message.get("text") or "[媒体/无文字]",
                message.get("media_count") or 0,
            ])
        sheet.column_dimensions["A"].width = 6
        sheet.column_dimensions["B"].width = 20
        sheet.column_dimensions["C"].width = 16
        sheet.column_dimensions["D"].width = 8
        sheet.column_dimensions["E"].width = 26
        sheet.column_dimensions["F"].width = 80
        sheet.column_dimensions["G"].width = 8
        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    def _seed_gates(self) -> bool:
        """Write the run file's gates into SQLite so decisions can be stored."""
        from .sop_engine import ensure_sop_schema, persist_run

        payload = self._run_payload()
        if not payload:
            return False
        try:
            self.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
            persist_run(self.settings, payload)
            return True
        except Exception:
            return False

    def _serve_local_file(self, raw: str) -> None:
        if not raw:
            self._send_json({"error": "path is required"}, 400)
            return
        try:
            target = Path(raw).resolve()
        except Exception:
            self._send_json({"error": "invalid path"}, 400)
            return
        allowed = [self.settings.media_dir.resolve(), self.settings.reports_dir.resolve()]
        if not any(target.is_relative_to(root) for root in allowed):
            self._send_json({"error": "path not allowed"}, 403)
            return
        if not target.exists() or not target.is_file():
            # Employee packages keep the snapshot only; fetch this one file
            # from the cloud read endpoint on demand.
            fetched = self._fetch_remote_media(target)
            if fetched is None:
                self._send_json({"error": "file not found"}, 404)
                return
            target = fetched
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _fetch_remote_media(self, target: Path) -> Path | None:
        """Try to download one missing media file from the read endpoint."""
        from .server_sync import fetch_media_file

        try:
            return fetch_media_file(self.settings, target.name)
        except Exception:
            return None


def run_workbench(
    settings: Settings,
    port: int = 5173,
    open_browser: bool = True,
    auto_sync: bool = False,
) -> None:
    frontend = Path(__file__).resolve().parents[1] / "frontend"
    if not frontend.exists():
        raise FileNotFoundError(f"frontend directory not found: {frontend}")
    WorkbenchHandler.settings = settings
    WorkbenchHandler.frontend_dir = frontend
    from . import background_sync

    WorkbenchHandler.sync_state = background_sync.STATE
    server = ThreadingHTTPServer(("127.0.0.1", int(port)), WorkbenchHandler)
    url = f"http://127.0.0.1:{int(port)}/"
    if auto_sync:
        background_sync.start_sync(settings)
    print(json.dumps({
        "url": url,
        "frontend": str(frontend),
        "run": str(settings.reports_dir / "sop_run.json"),
        "mode": "local_api",
    }, ensure_ascii=False, indent=2), flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
