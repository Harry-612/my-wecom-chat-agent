"""Read-only HTTP endpoint that serves the archive snapshot to employee PCs.

Employees must never hold the cloud SSH password, but they do need the latest
chat data.  This service exposes only:

* ``GET /health``            -- liveness + latest seq
* ``GET /download/archive.db`` -- the SQLite snapshot
* ``GET /download/media/<name>`` -- a media file under the media directory

It is deliberately member8950a and read-only.  It never serves anything outside the
two data paths, never serves config/credentials/keys, and requires a bearer
token (``ARCHIVE_READ_TOKEN``) that is far weaker than the SSH password and is
rotatable independently.
"""

from __future__ import annotations

from .local_paths import state_home

import hmac
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(os.environ.get("WECOM_AGENT_ROOT") or state_home())
DB_PATH = ROOT / "data" / "archive.db"
MEDIA_DIR = ROOT / "media"
TOKEN = os.environ.get("ARCHIVE_READ_TOKEN", "").strip()
PORT = int(os.environ.get("ARCHIVE_READ_PORT", "8787"))

# Paths that may never leave the server.
FORBIDDEN_PARTS = {"config", ".ssh", "private_key", "credentials", ".env", "tokenhub"}


def _authorized(handler: BaseHTTPRequestHandler) -> bool:
    if not TOKEN:
        return False
    supplied = handler.headers.get("Authorization", "")
    expected = "Bearer " + TOKEN
    return hmac.compare_digest(supplied, expected)


def _latest_seq() -> int | None:
    try:
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute("SELECT value FROM sync_state WHERE key='last_seq'").fetchone()
        except sqlite3.DatabaseError:
            row = None
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return int(row[0]) if row else None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json")

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path != "/api/llm":
            self._send_json(404, {"error": "not found"})
            return
        if not _authorized(self):
            self._send_json(401, {"error": "unauthorized"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 8_000_000:
            self._send_json(400, {"error": "bad body"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": "invalid JSON"})
            return
        self._proxy_llm(payload)

    def _model_chain(self) -> list[str]:
        """Models to try in order: chain env var, else the single model."""
        raw = os.environ.get("TOKENHUB_MODEL_CHAIN") or ""
        models = [item.strip().strip('"').strip("'") for item in raw.split(",") if item.strip()]
        if models:
            return models
        single = (os.environ.get("TOKENHUB_MODEL") or "").strip().strip('"').strip("'")
        return [single] if single else []

    def _ordered_models(self) -> list[str]:
        """Put the currently working model first so a spent quota is not retried."""
        chain = self._model_chain()
        if not chain:
            return []
        state_path = ROOT / "data" / "model_state.json"
        try:
            active = str(json.loads(state_path.read_text(encoding="utf-8")).get("active") or "")
        except Exception:
            active = ""
        now = int(time.time())
        blocked: dict = {}
        try:
            blocked = json.loads(state_path.read_text(encoding="utf-8")).get("unavailable") or {}
        except Exception:
            blocked = {}

        def usable(model: str) -> bool:
            item = blocked.get(model) or {}
            return not (item.get("until") and int(item["until"]) > now)

        ordered = [active] + [m for m in chain if m != active] if active in chain else list(chain)
        alive = [m for m in ordered if usable(m)]
        # If every model is cooling down, fall back to the full chain: quota
        # may have been topped up since the last attempt.
        return alive or ordered

    def _mark_unavailable(self, model: str, reason: str = "") -> None:
        """Remember a model that cannot serve us, so it is not retried every call.

        TokenHub answers 401006 (service not created) and 401008 (free trial
        exhausted) for models that appear in /models but cannot be called.  A
        chain of 30+ such models would otherwise cost a failed request each.
        """
        state_path = ROOT / "data" / "model_state.json"
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            state = {}
        blocked = state.get("unavailable") or {}
        blocked[model] = {"until": int(time.time()) + 1800, "reason": reason[:120]}
        state["unavailable"] = blocked
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def _clear_unavailable(self, model: str) -> None:
        state_path = ROOT / "data" / "model_state.json"
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            return
        blocked = state.get("unavailable") or {}
        if model in blocked:
            blocked.pop(model, None)
            state["unavailable"] = blocked
            try:
                state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass

    def _remember_model(self, model: str) -> None:
        state_path = ROOT / "data" / "model_state.json"
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps({"active": model, "since": int(time.time())}, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _proxy_llm(self, payload: dict) -> None:
        """Forward one chat request with the server-side key.

        Models are tried in ``TOKENHUB_MODEL_CHAIN`` order.  When one runs out
        of free quota (402/403/429 or a quota message) the next model is used
        and remembered, so the switch happens once rather than on every call.
        """
        base = (os.environ.get("TOKENHUB_BASE_URL") or "").strip().strip('"').strip("'").rstrip("/")
        key = (os.environ.get("TOKENHUB_API_KEY") or "").strip().strip('"').strip("'")
        if not base or not key:
            self._send_json(503, {"error": "model not configured on server"})
            return
        if payload.get("vision"):
            # Vision requests use their own chain: multimodal models are not in
            # the text chain and must not be skipped for text quota reasons.
            vision_chain = (os.environ.get("TOKENHUB_VISION_CHAIN") or "").strip().strip('"').strip("'")
            models = [m.strip() for m in vision_chain.split(",") if m.strip()]
            if not models:
                vision_model = (os.environ.get("TOKENHUB_VISION_MODEL") or "").strip().strip('"').strip("'")
                models = [vision_model] if vision_model else []
        else:
            models = self._ordered_models()
        if not models:
            self._send_json(503, {"error": "no model configured on server"})
            return
        quota_hints = ("quota", "insufficient", "balance", "exhaust", "limit exceeded", "not enough")
        errors: list[str] = []
        for index, model in enumerate(models):
            body = {
                "model": model,
                "messages": payload.get("messages") or [],
                "temperature": payload.get("temperature", 0.2),
                "max_tokens": payload.get("max_tokens", 1200),
            }
            request = urllib.request.Request(
                base + "/chat/completions",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=180) as response:
                    data = response.read()
                self._remember_model(model)
                self._clear_unavailable(model)
                try:
                    parsed = json.loads(data)
                    parsed["_model_used"] = model
                    parsed["_fallback"] = index > 0
                    data = json.dumps(parsed, ensure_ascii=False).encode("utf-8")
                except ValueError:
                    pass
                self._send(200, data, "application/json")
                return
            except urllib.error.HTTPError as exc:
                detail = exc.read()[:400].decode("utf-8", "ignore")
                errors.append(f"{model}: HTTP {exc.code} {detail[:120]}")
                lowered = detail.lower()
                # Switch models when the model itself is the problem: quota
                # exhausted, no permission, rate limited, service id unknown,
                # or an upstream outage.  A plain 400 on the payload stays put.
                switching = (
                    exc.code in (402, 403, 429, 500, 502, 503, 504)
                    or any(hint in lowered for hint in quota_hints)
                    or "401006" in detail
                    or "service id" in lowered
                    or "model does not match" in lowered
                    or "does not exist" in lowered
                )
                if switching:
                    # Keep walking the chain; the summary is reported after the
                    # loop so the operator sees one actionable message.
                    self._mark_unavailable(model, detail[:80])
                    continue
                self._send_json(502, {"error": f"upstream HTTP {exc.code}", "detail": detail, "tried": errors})
                return
            except (urllib.error.URLError, TimeoutError) as exc:
                errors.append(f"{model}: {type(exc).__name__}")
                if index + 1 < len(models):
                    continue
                self._send_json(502, {"error": f"upstream unreachable: {type(exc).__name__}", "tried": errors})
                return
        # Make the failure actionable instead of returning the last raw error.
        not_created = sum(1 for item in errors if "401006" in item)
        exhausted = sum(1 for item in errors if "401008" in item)
        parts = []
        if not_created:
            parts.append(f"{not_created} 个模型还没开通在线推理服务")
        if exhausted:
            parts.append(f"{exhausted} 个模型免费额度已用完且未开启后付")
        self._send_json(502, {
            "error": "no_model_available",
            "message_zh": "当前没有可用模型：" + "；".join(parts) + "。",
            "action": "请到 TokenHub 控制台「在线推理服务」为要用的模型创建服务，或为已耗尽额度的模型开启后付。",
            "console": "https://console.cloud.tencent.com/tokenhub/inference",
            "tried": errors[:8],
            "counts": {"not_created": not_created, "exhausted": exhausted, "total": len(models)},
        })

    def _model_status(self) -> dict:
        """Which model the proxy is using, and the fallback order."""
        chain = self._model_chain()
        state_path = ROOT / "data" / "model_state.json"
        state: dict = {}
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            state = {}
        active = state.get("active") or (chain[0] if chain else "")
        since = state.get("since")
        blocked = state.get("unavailable") or {}
        return {
            "chain": chain,
            "unavailable": sorted(blocked),
            "active": active,
            "switched_at": (
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since)) if isinstance(since, int) else ""
            ),
            "next": [model for model in chain if model != active],
        }

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]

        if path == "/health":
            # Include data freshness: a stalled collector must be visible, since
            # the WeCom archive only keeps 5 days.
            info: dict = {"ok": True, "latest_seq": _latest_seq()}
            try:
                conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
                row = conn.execute("select max(msgtime), count(*) from messages").fetchone()
                conn.close()
                latest_ms = row[0] or 0
                info["messages"] = row[1] or 0
                info["latest_message"] = (
                    time.strftime("%Y-%m-%d %H:%M", time.localtime(latest_ms / 1000)) if latest_ms else ""
                )
                stale_hours = round((time.time() * 1000 - latest_ms) / 3600000, 1) if latest_ms else None
                info["stale_hours"] = stale_hours
                if stale_hours is not None and stale_hours > 36:
                    info["ok"] = False
                    info["warning"] = f"采集可能已中断：最新消息已是 {stale_hours} 小时前（企微只保留 5 天）"
            except sqlite3.Error as exc:
                info["db_error"] = str(exc)[:120]
            self._send_json(200, info)
            return

        if not _authorized(self):
            self._send_json(401, {"error": "unauthorized"})
            return

        if path == "/api/model":
            self._send_json(200, self._model_status())
            return

        if path == "/download/archive.db":
            if not DB_PATH.exists():
                self._send_json(404, {"error": "archive not ready"})
                return
            self._send(200, DB_PATH.read_bytes(), "application/octet-stream")
            return

        if path.startswith("/download/media/"):
            name = path[len("/download/media/"):]
            if not name or "/" in name or "\\" in name or ".." in name:
                self._send_json(400, {"error": "bad name"})
                return
            target = MEDIA_DIR / name
            if not target.is_file():
                self._send_json(404, {"error": "not found"})
                return
            self._send(200, target.read_bytes(), "application/octet-stream")
            return

        self._send_json(404, {"error": "not found"})


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"archive-read serving {ROOT} on :{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
