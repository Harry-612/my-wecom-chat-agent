from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any, Iterator

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA


def _load_sdk(deps_dir: Path | None):
    if deps_dir and deps_dir.exists():
        sys.path.insert(0, str(deps_dir))
    try:
        from pyweworkfinance import WeWorkFinance
    except ImportError as exc:
        raise RuntimeError(
            "pyweworkfinance is unavailable; install requirements.txt or set AGENT_SDK_DEPS"
        ) from exc
    return WeWorkFinance


def _decrypt_random_key(private_key: RSA.RsaKey, value: str) -> str:
    plain = PKCS1_v1_5.new(private_key).decrypt(base64.b64decode(value), None)
    if plain is None:
        raise ValueError("RSA random key decrypt failed; private/public key mismatch")
    return plain.decode("utf-8")


class WeComArchiveClient:
    def __init__(self, credentials: dict[str, Any], deps_dir: Path | None = None):
        cfg = credentials.get("wecom_archive") or {}
        required = ["corpid", "secret", "private_key_path"]
        missing = [key for key in required if not cfg.get(key)]
        if missing:
            raise ValueError(f"missing wecom_archive keys: {', '.join(missing)}")
        self._sdk_cls = _load_sdk(deps_dir)
        self._sdk = self._sdk_cls(
            cfg["corpid"], cfg["secret"], default_timeout=int(cfg.get("timeout", 10))
        )
        private_key_path = Path(cfg["private_key_path"]).expanduser()
        if not private_key_path.is_absolute():
            # Relative key paths travel with the credentials file, which keeps
            # a copied agent bundle usable on another employee computer.
            private_key_path = Path(credentials.get("_credentials_path", "")).parent / private_key_path
        with private_key_path.open("r", encoding="utf-8") as fh:
            self._private_key = RSA.import_key(fh.read())

    def fetch_decrypted(self, seq: int, limit: int = 1000, timeout: int = 10) -> Iterator[tuple[int, dict]]:
        """Yield (seq, plaintext message) without exposing encrypted payloads."""
        next_seq = int(seq)
        while True:
            response = self._sdk.get_chat_data(seq=next_seq, limit=limit, timeout=timeout)
            items = response.chatdata or []
            if not items:
                return
            for item in items:
                message_key = _decrypt_random_key(self._private_key, item.encrypt_random_key)
                message = self._sdk.decrypt_data(message_key, item.encrypt_chat_msg)
                yield int(item.seq), message
                next_seq = max(next_seq, int(item.seq))
            if len(items) < limit:
                return

    def download_media(self, sdk_file_id: str, output: Path, timeout: int = 30) -> int:
        output.parent.mkdir(parents=True, exist_ok=True)
        index_buf = None
        total = 0
        with output.open("wb") as fh:
            while True:
                part = self._sdk.get_media_data(
                    sdk_fileid=sdk_file_id, index_buf=index_buf, timeout=timeout
                )
                fh.write(part.data)
                total += len(part.data)
                if part.is_finish:
                    return total
                index_buf = part.outindexbuf


def media_ids(message: dict) -> list[tuple[str, str]]:
    """Return unique (media_type, sdk_file_id) pairs, including mixed/chatrecord items."""
    supported = {"image", "voice", "video", "file", "link", "emotion", "ChatRecordImage", "ChatRecordFile"}
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def walk(node: object, hint: str | None = None) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item, hint)
            return
        if not isinstance(node, dict):
            if isinstance(node, str) and node.lstrip().startswith("{"):
                try:
                    walk(json.loads(node), hint)
                except json.JSONDecodeError:
                    pass
            return
        node_type = str(node.get("msgtype") or node.get("type") or hint or "")
        media_type = {
            "ChatRecordImage": "image",
            "ChatRecordFile": "file",
        }.get(node_type, node_type if node_type in supported else hint)
        value = node.get("sdkfileid") or node.get("sdk_file_id")
        if value and media_type in {"image", "voice", "video", "file", "link", "emotion"}:
            item = (media_type, str(value))
            if item not in seen:
                seen.add(item)
                found.append(item)
        for key, value in node.items():
            child_hint = key if key in {"image", "voice", "video", "file", "link", "emotion", "ChatRecordImage", "ChatRecordFile"} else media_type
            walk(value, child_hint)

    walk(message)
    return found

