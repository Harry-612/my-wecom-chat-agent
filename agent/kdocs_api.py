"""金山开放平台服务端客户端：把整理结果真正写进金山表（项目内闭环，不依赖外部连接器）。

凭证放在 config/kdocs_app.json：
    {"app_id": "AK...", "app_secret": "...", "sign_enabled": true,
     "tables": {"worklog": {"file_id": "...", "sheet_id": 1}, ...}}

鉴权两种模式：
- 只开「应用授权」时，带 Authorization: Bearer {access_token} 即可；
- 开发者后台开了「安全设置 → API 签名」时，还要带 KSO-1 签名头。
  签名串＝"KSO-1" + Method + RequestURI + ContentType + KsoDate + sha256(RequestBody)，
  用 app_secret 做 HMAC-SHA256，十六进制输出。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import formatdate
from typing import Any

BASE = "https://openapi.wps.cn"
TOKEN_PATH = "/oauth2/token"
_TIMEOUT = 30


class KdocsError(RuntimeError):
    """金山接口返回的错误，message 里带 code + msg，方便页面直接展示。"""


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest() if data else ""


def kso1_signature(secret_key: str, method: str, request_uri: str,
                   content_type: str, kso_date: str, body: bytes) -> str:
    """KSO-1 签名（纯函数，便于用官方测试向量校验）。

    签名串 = "KSO-1" + Method + RequestURI + ContentType + KsoDate + sha256(RequestBody)
    HMAC-SHA256 的 key 是应用密钥，输出十六进制。
    """
    to_sign = "KSO-1" + method + request_uri + content_type + kso_date + _sha256_hex(body)
    return hmac.new(secret_key.encode("utf-8"), to_sign.encode("utf-8"),
                    hashlib.sha256).hexdigest()


class KdocsClient:
    def __init__(self, app_id: str, app_secret: str, *, sign_enabled: bool = True) -> None:
        self.app_id = str(app_id or "").strip()
        self.app_secret = str(app_secret or "").strip()
        self.sign_enabled = bool(sign_enabled)
        self._token = ""
        self._token_expire = 0.0

    # ---------- 鉴权 ----------

    def _kso1_headers(self, method: str, path: str, content_type: str, body: bytes) -> dict[str, str]:
        if not self.sign_enabled:
            return {}
        kso_date = formatdate(usegmt=True)
        sig = kso1_signature(self.app_secret, method, path, content_type, kso_date, body)
        return {"X-Kso-Date": kso_date,
                "X-Kso-Authorization": "KSO-1 %s:%s" % (self.app_id, sig)}

    def token(self) -> str:
        if self._token and time.time() < self._token_expire:
            return self._token
        if not (self.app_id and self.app_secret):
            raise KdocsError("未配置金山应用凭证（app_id / app_secret）")
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self.app_id,
            "client_secret": self.app_secret,
        }).encode("utf-8")
        req = urllib.request.Request(
            BASE + TOKEN_PATH, data=body, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise KdocsError("获取 access_token 失败：HTTP %s %s" %
                             (exc.code, exc.read().decode("utf-8", "replace")[:200]))
        except Exception as exc:  # noqa: BLE001
            raise KdocsError("获取 access_token 失败：%s" % exc)
        token = str(data.get("access_token") or "")
        if not token:
            raise KdocsError("获取 access_token 失败：%s" % json.dumps(data, ensure_ascii=False)[:200])
        # expires_in 常见 7200 秒，提前 5 分钟换新的
        self._token = token
        self._token_expire = time.time() + max(60, int(data.get("expires_in") or 7200) - 300)
        return token

    # ---------- 通用请求 ----------

    def request(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        params = None
        if "?" in path:
            path, params = path.split("?", 1)
        request_uri = path + ("?" + params if params else "")
        raw = b""
        content_type = "application/json"
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Authorization": "Bearer " + self.token(),
            "Content-Type": content_type,
            "Accept": "application/json",
        }
        headers.update(self._kso1_headers(method, request_uri, content_type, raw))
        req = urllib.request.Request(BASE + request_uri, data=raw or None, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
                text = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise KdocsError("金山接口 %s %s 失败：HTTP %s %s" %
                             (method, path, exc.code, detail))
        except Exception as exc:  # noqa: BLE001
            raise KdocsError("金山接口 %s %s 网络异常：%s" % (method, path, exc))
        try:
            data = json.loads(text)
        except ValueError:
            raise KdocsError("金山接口返回非 JSON：%s" % text[:200])
        code = data.get("code")
        if code not in (0, "0", None):
            raise KdocsError("金山接口返回错误 %s：%s" %
                             (code, str(data.get("msg") or data.get("message") or "")[:200]))
        return data

    # ---------- 多维表（奥塔表） ----------

    def dbsheet_schema(self, file_id: str) -> dict[str, Any]:
        return self.request("GET", "/v7/coop/dbsheet/%s/schema" % file_id)

    def dbsheet_create_records(self, file_id: str, sheet_id: str | int,
                              records: list[dict[str, Any]]) -> dict[str, Any]:
        payload = {"prefer_id": False, "records": records}
        return self.request("POST",
                            "/v7/coop/dbsheet/%s/sheets/%s/records/create" % (file_id, sheet_id),
                            payload)

    # ---------- 普通表格（xlsx） ----------

    def sheets(self, file_id: str) -> list[dict[str, Any]]:
        data = self.request("GET", "/v7/airsheet/%s/worksheets" % file_id)
        return list(((data.get("data") or {}).get("sheets")) or [])

    def append_rows(self, file_id: str, sheet_id: int, rows: list[list[Any]],
                    start_row: int, start_col: int = 0) -> dict[str, Any]:
        """从 (start_row, start_col) 开始写入一块二维数据，只新增不覆盖已有行。

        start_col 用来写「只填某几列」的表，例如新品对接表只写 M/N/O。
        """
        if not rows:
            return {"ok": True, "written": 0}
        width = max(len(r) for r in rows)
        grid = [list(r) + [""] * (width - len(r)) for r in rows]
        op = {
            "op_type": "cell_operation_type_formula",
            "row_from": start_row,
            "row_to": start_row + len(grid) - 1,
            "col_from": start_col,
            "col_to": start_col + width - 1,
            "formula": grid,
        }
        return self.request("POST",
                            "/v7/airsheet/%s/worksheets/%s/range_data/batch_update" % (file_id, sheet_id),
                            {"range_data": [op]})


def load_config(path) -> dict[str, Any]:
    """读 kdocs_app.json；文件不存在返回空 dict，让上层给出「未配置」提示。"""
    from pathlib import Path

    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise KdocsError("kdocs_app.json 解析失败：%s" % exc)
    if not (data.get("app_id") and data.get("app_secret")):
        return {}
    return data


def client_from_config(cfg: dict[str, Any]) -> KdocsClient:
    return KdocsClient(cfg["app_id"], cfg["app_secret"],
                       sign_enabled=bool(cfg.get("sign_enabled", True)))
