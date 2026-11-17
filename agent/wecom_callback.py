#!/usr/bin/env python3
"""企业微信「接收消息服务器」回调服务。

职责：
- GET  ：响应企微的 URL 有效性校验（msg_signature/timestamp/nonce/echostr 验签 + AES 解密 echostr），
         把解密后的明文原样返回。
- POST ：接收企微推送的事件（明文 XML 里是 <Encrypt>），验签、解密、落日志，返回 success。

依赖：标准库 + pycryptodome（与企微会话存档共用，venv 内已装）。
配置：全部从环境变量读取，由 systemd 的 EnvironmentFile 注入。
"""
from __future__ import annotations

from .local_paths import state_home

import base64
import hashlib
import os
import re
import socket
import struct
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from Crypto.Cipher import AES

TOKEN = os.environ.get("WECOM_CALLBACK_TOKEN", "").strip()
AES_KEY = os.environ.get("WECOM_CALLBACK_AESKEY", "").strip()
CORP_ID = os.environ.get("WECOM_CORPID", "").strip()
PORT = int(os.environ.get("WECOM_CALLBACK_PORT", "8765"))
LOG_PATH = os.environ.get("WECOM_CALLBACK_LOG") or str(state_home() / "logs" / "wecom_callback.log")


def _aes_key() -> bytes:
    # EncodingAESKey 是 43 位 base64，补一个 '=' 后解出 32 字节
    return base64.b64decode(AES_KEY + "=")


def _unpad(data: bytes) -> bytes:
    if not data:
        return data
    pad = data[-1]
    if 1 <= pad <= 32 and data.endswith(bytes([pad]) * pad):
        return data[:-pad]
    return data


def _decrypt(enc_b64: str) -> str:
    """解密企微消息体：16 字节随机串 + 4 字节长度(网络序) + 明文 + receiveid。"""
    cipher = AES.new(_aes_key(), AES.MODE_CBC, _aes_key()[:16])
    plain = _unpad(cipher.decrypt(base64.b64decode(enc_b64)))
    if len(plain) < 20:
        return ""
    msg_len = struct.unpack("!I", plain[16:20])[0]
    return plain[20:20 + msg_len].decode("utf-8", "replace")


def _verify(sig: str, timestamp: str, nonce: str, enc: str) -> bool:
    raw = "".join(sorted([TOKEN, timestamp, nonce, enc]))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest() == (sig or "")


def _log(line: str) -> None:
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + line + "\n")
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    server_version = "wecom-callback"

    def log_message(self, *args):  # 静音默认访问日志，避免 journal 被刷
        return

    def _text(self, code: int, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        q = parse_qs(urlparse(self.path).query)
        sig = (q.get("msg_signature") or [""])[0]
        ts = (q.get("timestamp") or [""])[0]
        nonce = (q.get("nonce") or [""])[0]
        echostr = (q.get("echostr") or [""])[0]
        if not all([sig, ts, nonce, echostr]):
            _log(f"GET 参数不全 path={self.path[:120]}")
            return self._text(400, "missing params")
        if not _verify(sig, ts, nonce, echostr):
            _log("GET 验签失败（Token 不匹配？）")
            return self._text(403, "bad signature")
        try:
            plain = _decrypt(echostr)
        except Exception as exc:  # noqa: BLE001
            _log(f"GET 解密失败：{type(exc).__name__}: {exc}")
            return self._text(500, "decrypt failed")
        _log(f"GET 验签通过，明文长度={len(plain)}")
        return self._text(200, plain)

    def do_POST(self):  # noqa: N802
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        q = parse_qs(urlparse(self.path).query)
        sig = (q.get("msg_signature") or [""])[0]
        ts = (q.get("timestamp") or [""])[0]
        nonce = (q.get("nonce") or [""])[0]
        m = re.search(r"<Encrypt><!\[CDATA\[(.+?)\]\]></Encrypt>", body) or \
            re.search(r"<Encrypt>(.+?)</Encrypt>", body)
        enc = m.group(1) if m else ""
        if not enc:
            _log("POST 无 Encrypt 字段")
            return self._text(200, "success")
        if sig and not _verify(sig, ts, nonce, enc):
            _log("POST 验签失败")
            return self._text(403, "bad signature")
        try:
            xml = _decrypt(enc)
        except Exception as exc:  # noqa: BLE001
            _log(f"POST 解密失败：{type(exc).__name__}: {exc}")
            return self._text(200, "success")
        etype = re.search(r"<Event>(?:<!\[CDATA\[)?(.+?)(?:\]\]>)?</Event>", xml)
        ekey = re.search(r"<EventKey>(?:<!\[CDATA\[)?(.+?)(?:\]\]>)?</EventKey>", xml)
        _log(f"POST 事件 type={etype.group(1) if etype else '-'} key={ekey.group(1) if ekey else '-'}")
        with open(os.path.dirname(LOG_PATH) + "/wecom_callback_events.log", "a", encoding="utf-8") as fh:
            fh.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n{xml}\n")
        return self._text(200, "success")


def main() -> None:
    if not (TOKEN and AES_KEY):
        raise SystemExit("缺少 WECOM_CALLBACK_TOKEN / WECOM_CALLBACK_AESKEY")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    _log(f"回调服务启动，监听 127.0.0.1:{PORT}，corpid={CORP_ID}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
