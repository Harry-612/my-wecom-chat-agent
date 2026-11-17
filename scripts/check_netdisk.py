"""Check the original Windows SMB configuration without creating a remote file."""

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime
import json
import os
from pathlib import Path
import socket


def check(legacy_root):
    from agent.netdisk_auth import load_credentials, portable_unprotect

    result = dict(configured=False,connection_verified=False,writable_condition="unknown",
                  checked_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                  actual_upload_tested=False,stage="configuration",error_code=None)
    directory = legacy_root / "config"
    cfg = json.loads((directory / "credentials.local.json").read_text(encoding="utf-8-sig"))["netdisk"]
    host, share = str(cfg.get("host") or "").strip(), str(cfg.get("share") or "").strip()
    if not host or not share or any(c in host + share for c in "\\/"):
        return result
    encrypted = directory / "netdisk.credentials.enc"
    portable = directory / "netdisk.credentials.portable.json"
    result["configured"] = encrypted.is_file() or portable.is_file()
    result["stage"] = "smb_tcp"
    try:
        with socket.create_connection((host, 445), timeout=5):
            pass
    except OSError as exc:
        result["error_code"] = getattr(exc,"winerror",None) or exc.errno or type(exc).__name__
        return result
    result["stage"] = "credentials"
    creds = load_credentials(encrypted)
    if not creds and portable.is_file():
        pass_file = directory / "netdisk.passphrase.local.txt"
        if pass_file.is_file():
            creds = json.loads(portable_unprotect(json.loads(portable.read_text(encoding="utf-8-sig")),
                                                 pass_file.read_text(encoding="utf-8-sig").strip()))
    if not creds or str(creds.get("host","")).casefold() != host.casefold() or str(creds.get("share","")).casefold() != share.casefold():
        return result
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    token = wintypes.HANDLE()
    adv.LogonUserW.argtypes = [wintypes.LPCWSTR]*3 + [wintypes.DWORD,wintypes.DWORD,ctypes.POINTER(wintypes.HANDLE)]
    adv.ImpersonateLoggedOnUser.argtypes = [wintypes.HANDLE]
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,
                                   wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    invalid = ctypes.c_void_p(-1).value

    def open_directory(path, access):
        # OPEN_EXISTING + BACKUP_SEMANTICS opens a directory only. No create,
        # write, delete or rename is issued for either of these permission probes.
        h = kernel.CreateFileW(path,access,7,None,3,0x02000000,None)
        if h == invalid:
            return ctypes.get_last_error()
        kernel.CloseHandle(h)
        return 0

    result["stage"] = "authentication"
    account = creds["username"]
    domain, user = (account.split("\\",1) if "\\" in account else (None,account))
    if not adv.LogonUserW(user,domain,creds["password"],9,3,ctypes.byref(token)):
        result["error_code"] = ctypes.get_last_error()
        return result
    try:
        if not adv.ImpersonateLoggedOnUser(token):
            result["error_code"] = ctypes.get_last_error()
            return result
        try:
            unc = "\\\\" + host + "\\" + share
            result["stage"] = "share_read"
            code = open_directory(unc, 0x1)   # FILE_LIST_DIRECTORY
            if code:
                result["error_code"] = code
                return result
            result["connection_verified"] = True
            result["stage"] = "target_read"
            target = unc + "\\AI\\AI整理"
            code = open_directory(target,0x1)
            result["target_exists"] = code == 0
            if code in (2,3):
                parent = unc + "\\AI"
                parent_code = open_directory(parent,0x1)
                if parent_code not in (0,2,3):
                    result["error_code"] = parent_code
                    return result
                existing = parent if parent_code == 0 else unc
                code = open_directory(existing,0x2 | 0x4)
                result["parent_create_rights"] = "allowed" if not code else "denied" if code == 5 else "unknown"
                result["stage"] = "target_missing"
                result["error_code"] = code or None
                return result
            if code:
                result["error_code"] = code
                return result
            result["stage"] = "target_add_rights"
            code = open_directory(target,0x2 | 0x4)  # FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY
            result["writable_condition"] = "allowed" if not code else "denied" if code == 5 else "unknown"
            result["error_code"] = code or None
            return result
        finally:
            adv.RevertToSelf()
    finally:
        kernel.CloseHandle(token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy-root",type=Path,required=True)
    parser.add_argument("--output",type=Path)
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("需要在保存原始 SMB 配置的 Windows 主机运行。")
    try:
        outcome = check(args.legacy_root)
    except Exception as exc:
        outcome = dict(configured=False,connection_verified=False,writable_condition="unknown",
                       checked_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                       actual_upload_tested=False,stage="check_error",error_code=type(exc).__name__)
    encoded=json.dumps(outcome,ensure_ascii=False,indent=2)
    if args.output:
        path=args.output.resolve()
        if path.name != "netdisk-check.json" or str(path).startswith("\\\\"):
            parser.error("结果只能写入本地 netdisk-check.json。")
        path.write_text(encoded+"\n",encoding="utf-8")
    print(encoded)
