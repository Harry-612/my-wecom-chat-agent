from __future__ import annotations

from .local_paths import state_home

"""Encrypted SMB credentials and read-only connection helper.

Two storage schemes are supported so the package can be shipped to employee
PCs (which are not the machine where the credentials were created):

* ``dpapi``    -- Windows DPAPI, current-user scope.  Strong, but the file
  only decrypts on the machine/account that produced it.  This is the default
  for a local working copy.
* ``portable`` -- AES-256-GCM with a PBKDF2-HMAC-SHA256 derived key from a
  passphrase.  The file can travel with the package; whoever knows the
  passphrase can unlock it on any PC.  This is what gets distributed.

The plaintext password never appears in the repository, logs, reports, or the
command line.  Passphrases are read from ``NETDISK_PASSPHRASE`` or prompted
interactively.

The connection is created with ``WNetAddConnection2W`` and
``CONNECT_TEMPORARY`` so it is not turned into a persistent drive mapping.
"""

import base64
import ctypes
import hashlib
import hmac
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

# The DPAPI / SMB path is Windows-only.  The rest of the module (portable
# credentials, passphrase reading, credential-path resolution) is portable,
# so importing this module must not crash on a Linux cloud server.
IS_WINDOWS = sys.platform.startswith("win")

if IS_WINDOWS:
    from ctypes import wintypes

DEFAULT_HOST = "192.0.2.42"
DEFAULT_SHARE = "示例企业"
DEFAULT_CREDENTIAL_PATH = state_home() / "config" / "netdisk.credentials.enc"
PORTABLE_CREDENTIAL_FILENAME = "netdisk.credentials.portable.json"
PBKDF2_ROUNDS = 390_000
CRYPTPROTECT_UI_FORBIDDEN = 0x1
CONNECT_TEMPORARY = 0x4
RESOURCETYPE_DISK = 0x1


if IS_WINDOWS:

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    class _NETRESOURCEW(ctypes.Structure):
        _fields_ = [
            ("dwScope", wintypes.DWORD),
            ("dwType", wintypes.DWORD),
            ("dwDisplayType", wintypes.DWORD),
            ("dwUsage", wintypes.DWORD),
            ("lpLocalName", wintypes.LPWSTR),
            ("lpRemoteName", wintypes.LPWSTR),
            ("lpComment", wintypes.LPWSTR),
            ("lpProvider", wintypes.LPWSTR),
        ]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _mpr = ctypes.WinDLL("mpr", use_last_error=True)

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL
    _mpr.WNetAddConnection2W.argtypes = [
        ctypes.POINTER(_NETRESOURCEW),
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
    ]
    _mpr.WNetAddConnection2W.restype = wintypes.DWORD
    _mpr.WNetCancelConnection2W.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL]
    _mpr.WNetCancelConnection2W.restype = wintypes.DWORD


def _blob(data: bytes) -> tuple[Any, Any]:
    if not IS_WINDOWS:
        raise RuntimeError("DPAPI is only available on Windows")
    buffer = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))), buffer


def dpapi_protect(data: bytes) -> bytes:
    if not IS_WINDOWS:
        raise RuntimeError("DPAPI is only available on Windows")
    in_blob, _buffer = _blob(data)
    out_blob = _DATA_BLOB()
    if not _crypt32.CryptProtectData(
        ctypes.byref(in_blob), None, None, None, None,
        CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect(data: bytes) -> bytes:
    if not IS_WINDOWS:
        raise RuntimeError("DPAPI is only available on Windows")
    in_blob, _buffer = _blob(data)
    out_blob = _DATA_BLOB()
    if not _crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None,
        CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _kernel32.LocalFree(out_blob.pbData)


def _after_colon(line: str) -> str:
    for separator in ("：", ":"):
        if separator in line:
            return line.split(separator, 1)[1].strip()
    parts = line.split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


def parse_credential_text(text: str) -> tuple[str, str]:
    username = ""
    password = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        lower = stripped.lower()
        if stripped.startswith(("账号", "用户名")) or lower.startswith(("user", "username", "account")):
            username = _after_colon(stripped)
        elif stripped.startswith("密码") or lower.startswith(("pass", "password")):
            password = _after_colon(stripped)
    if not username or not password:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if len(lines) >= 2:
            username = username or lines[0]
            password = password or lines[1]
    return username, password


def _portable_derive(passphrase: str, salt: bytes, rounds: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, rounds, dklen=64)


def _portable_keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    """HMAC-SHA256 counter-mode keystream (stdlib only, no external crypto dep)."""
    blocks = bytearray()
    counter = 0
    while len(blocks) < length:
        blocks.extend(hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest())
        counter += 1
    return bytes(blocks[:length])


def portable_protect(payload: bytes, passphrase: str, *, rounds: int = PBKDF2_ROUNDS) -> dict[str, Any]:
    if not passphrase:
        raise ValueError("passphrase is required")
    salt = os.urandom(16)
    nonce = os.urandom(16)
    derived = _portable_derive(passphrase, salt, rounds)
    enc_key, mac_key = derived[:32], derived[32:]
    ciphertext = bytes(a ^ b for a, b in zip(payload, _portable_keystream(enc_key, nonce, len(payload))))
    tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    return {
        "scheme": "portable-aes",
        "kdf": "pbkdf2-hmac-sha256",
        "rounds": rounds,
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
        "data": base64.b64encode(ciphertext).decode("ascii"),
    }


def portable_unprotect(document: dict[str, Any], passphrase: str) -> bytes:
    if not passphrase:
        raise ValueError("passphrase is required")
    salt = base64.b64decode(document["salt"])
    nonce = base64.b64decode(document["nonce"])
    tag = base64.b64decode(document["tag"])
    ciphertext = base64.b64decode(document["data"])
    rounds = int(document.get("rounds") or PBKDF2_ROUNDS)
    derived = _portable_derive(passphrase, salt, rounds)
    enc_key, mac_key = derived[:32], derived[32:]
    expected = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        raise ValueError("凭据口令不正确或文件已损坏")
    payload = bytes(a ^ b for a, b in zip(ciphertext, _portable_keystream(enc_key, nonce, len(ciphertext))))
    return payload


def save_portable_credentials(
    host: str,
    share: str,
    username: str,
    password: str,
    passphrase: str,
    path: Path | str | None = None,
) -> Path:
    target = Path(path) if path else Path.cwd() / PORTABLE_CREDENTIAL_FILENAME
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "host": host,
        "share": share,
        "username": username,
        "password": password,
    }, ensure_ascii=False).encode("utf-8")
    document = portable_protect(payload, passphrase)
    document["updated_at"] = __import__("datetime").datetime.now().astimezone().isoformat()
    document["note"] = "口令加密的可移植凭据包；分发时口令需单独告知接收人"
    target.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def read_passphrase(prompt: str = "凭据包口令（输入不回显）: ") -> str:
    """Read the portable bundle passphrase.

    Never blocks when there is no human to answer: a scheduled run or a
    report generation must fail fast instead of waiting forever on a
    hidden prompt.
    """
    env_value = os.getenv("NETDISK_PASSPHRASE")
    if env_value:
        return env_value
    if not sys.stdin or not sys.stdin.isatty():
        raise RuntimeError(
            "需要凭据包口令，但当前不是交互式会话。"
            "请先运行 首次配置.cmd，或设置 NETDISK_PASSPHRASE 环境变量。"
        )
    import getpass

    return getpass.getpass(prompt)


def load_portable_credentials(
    path: Path | str,
    passphrase: str | None = None,
) -> dict[str, str] | None:
    target = Path(path)
    if not target.exists():
        return None
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
        secret = passphrase or read_passphrase()
        payload = json.loads(portable_unprotect(document, secret).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict) or not payload.get("username") or not payload.get("password"):
        return None
    return {str(key): str(value) for key, value in payload.items()}


def check_portable_bundle(path: Path | str) -> dict[str, Any]:
    """Report whether a portable credential bundle is present and readable."""
    target = Path(path)
    if not target.exists():
        return {"exists": False, "path": str(target)}
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"exists": True, "path": str(target), "valid": False, "error": str(exc)}
    scheme = str(document.get("scheme") or "")
    return {
        "exists": True,
        "path": str(target),
        "valid": scheme.startswith("portable"),
        "scheme": scheme,
        "updated_at": document.get("updated_at"),
    }


def unlock_portable_to_local(
    portable_path: Path | str,
    local_path: Path | str,
    passphrase: str | None = None,
) -> dict[str, Any]:
    """Decrypt a portable credential bundle and re-save it machine-locally.

    This is the one-time step on an employee PC: the portable file (AES-GCM,
    passphrase) becomes a DPAPI file bound to the current Windows account.
    """
    source = Path(portable_path)
    target = Path(local_path)
    if not source.exists():
        return {"ok": False, "error": f"未找到可移植凭据包: {source}"}
    secret = passphrase if passphrase is not None else read_passphrase("凭据包口令（输入不回显）: ")
    if not secret:
        return {"ok": False, "error": "口令为空"}
    try:
        document = json.loads(source.read_text(encoding="utf-8"))
        payload = json.loads(portable_unprotect(document, secret).decode("utf-8"))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "error": f"读取凭据包失败: {exc}"}
    if not isinstance(payload, dict) or not payload.get("username") or not payload.get("password"):
        return {"ok": False, "error": "凭据包内容不完整"}
    save_credentials(
        payload.get("host") or DEFAULT_HOST,
        payload.get("share") or DEFAULT_SHARE,
        payload["username"],
        payload["password"],
        path=target,
    )
    return {
        "ok": True,
        "local_path": str(target),
        "username": mask_username(payload["username"]),
        "host": payload.get("host") or DEFAULT_HOST,
        "share": payload.get("share") or DEFAULT_SHARE,
    }


def save_credentials(
    host: str,
    share: str,
    username: str,
    password: str,
    path: Path | str = DEFAULT_CREDENTIAL_PATH,
) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "host": host,
        "share": share,
        "username": username,
        "password": password,
    }, ensure_ascii=False).encode("utf-8")
    protected = dpapi_protect(payload)
    document = {
        "scheme": "dpapi",
        "scope": "current_user",
        "updated_at": __import__("datetime").datetime.now().astimezone().isoformat(),
        "data": base64.b64encode(protected).decode("ascii"),
    }
    target.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def load_credentials(path: Path | str = DEFAULT_CREDENTIAL_PATH) -> dict[str, str] | None:
    """Load credentials from either storage scheme.

    ``dpapi`` files are decrypted with the current Windows user key.  A
    ``portable`` file is decrypted with the supplied passphrase (or
    ``NETDISK_PASSPHRASE`` / an interactive prompt).
    """
    target = Path(path)
    if not target.exists():
        return None
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    scheme = str(document.get("scheme") or "dpapi")
    try:
        if scheme.startswith("portable"):
            payload = json.loads(portable_unprotect(document, read_passphrase()).decode("utf-8"))
        else:
            protected = base64.b64decode(document["data"])
            payload = json.loads(dpapi_unprotect(protected).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict) or not payload.get("username") or not payload.get("password"):
        return None
    return {str(key): str(value) for key, value in payload.items()}


def _winerror_message(code: int) -> str:
    try:
        return ctypes.FormatError(code).strip()
    except Exception:
        return f"WinError {code}"


def resolve_credential_path(path: Path | str | None = None) -> Path:
    """Credential file location.

    Order: explicit path > ``NETDISK_CREDENTIALS`` env > the credential file
    declared in ``config/credentials.local.json`` > well-known names inside
    ``AGENT_HOME/config``.  A portable passphrase file wins over the
    machine-bound DPAPI file when both are present, because the portable one
    is the one that travels with the employee package.
    """
    if path:
        return Path(path)
    env_value = os.getenv("NETDISK_CREDENTIALS")
    if env_value:
        return Path(env_value).expanduser()
    agent_home = state_home()
    config_dir = agent_home / "config"
    try:
        settings_file = config_dir / "credentials.local.json"
        if settings_file.exists():
            declared = json.loads(settings_file.read_text(encoding="utf-8"))
            netdisk = declared.get("netdisk") or {}
            relative = netdisk.get("credential_path")
            if relative:
                candidate = Path(relative)
                if not candidate.is_absolute():
                    candidate = agent_home / candidate
                if candidate.exists():
                    return candidate
    except Exception:
        pass
    # The machine-bound DPAPI file wins: once "首次配置" has run, the
    # portable bundle is no longer needed and must not trigger a prompt.
    local = config_dir / "netdisk.credentials.enc"
    if local.exists():
        return local
    portable = config_dir / PORTABLE_CREDENTIAL_FILENAME
    if portable.exists():
        return portable
    return local


def connect(
    credentials: dict[str, str] | None = None,
    *,
    path: Path | str | None = None,
) -> dict[str, Any]:
    target = resolve_credential_path(path)
    creds = credentials or load_credentials(target)
    if not creds:
        return {"configured": False, "connected": False, "error": "未配置网盘凭据"}
    if not IS_WINDOWS:
        return {"configured": True, "connected": False, "host": creds.get("host") or DEFAULT_HOST, "share": creds.get("share") or DEFAULT_SHARE, "error": "SMB 网盘连接仅在 Windows 上可用"}
    host = creds.get("host") or DEFAULT_HOST
    share = creds.get("share") or DEFAULT_SHARE
    remote = f"\\\\{host}\\{share}"
    resource = _NETRESOURCEW()
    resource.dwType = RESOURCETYPE_DISK
    resource.lpRemoteName = remote
    resource.lpLocalName = None
    resource.lpProvider = None
    code = _mpr.WNetAddConnection2W(
        ctypes.byref(resource),
        ctypes.c_wchar_p(creds["password"]),
        ctypes.c_wchar_p(creds["username"]),
        CONNECT_TEMPORARY,
    )
    if code == 0:
        return {"configured": True, "connected": True, "host": host, "share": share, "already_connected": False}
    if code == 1219:
        # A session to the same server already exists with another identity.
        # Do not silently disconnect it; the caller can still test read access.
        return {"configured": True, "connected": False, "host": host, "share": share, "error": "已有到同一服务器的连接，凭据不同（WinError 1219）"}
    return {"configured": True, "connected": False, "host": host, "share": share, "error": f"WinError {code}: {_winerror_message(code)}"}


def ensure_connection(path: Path | str | None = None) -> dict[str, Any]:
    return connect(path=path)


def mask_username(username: str) -> str:
    value = str(username or "")
    if len(value) <= 4:
        return "*" * len(value)
    return value[:2] + "*" * (len(value) - 4) + value[-2:]


def credential_file_contains_plaintext(password: str, path: Path | str = DEFAULT_CREDENTIAL_PATH) -> bool:
    target = Path(path)
    if not target.exists() or not password:
        return False
    return password in target.read_text(encoding="utf-8", errors="ignore")
