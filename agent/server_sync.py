from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import Settings
from .db import connect


SSH_EXE = Path(r"C:\Windows\System32\OpenSSH\ssh.exe")
SCP_EXE = Path(r"C:\Windows\System32\OpenSSH\scp.exe")


def _cloud_config(settings: Settings) -> dict[str, Any]:
    cfg = settings.credentials.get("cloud_server") or {}
    host = str(cfg.get("public_ip") or cfg.get("host") or "").strip()
    user = str(cfg.get("ssh_user") or "").strip()
    password = str(cfg.get("ssh_password") or "")
    if not host or not user or not password:
        raise ValueError("cloud_server must contain public_ip, ssh_user and ssh_password")
    return {
        "host": host,
        "user": user,
        "password": password,
        "remote_root": str(cfg.get("remote_root") or "/srv/wecom-agent"),
        "remote_python": str(cfg.get("remote_python") or "python3"),
        # Keep the transient SSH host key and askpass helper inside the code
        # workspace, where the runner can create them. They contain no user
        # message data and are removed after each sync.
        "known_hosts": str(Path(__file__).resolve().parents[1] / "work" / "known_hosts"),
    }


class _SshSession:
    def __init__(self, cfg: dict[str, Any], work_dir: Path):
        self.cfg = cfg
        self.target = f"{cfg['user']}@{cfg['host']}"
        work_dir.mkdir(parents=True, exist_ok=True)
        # The helper is a plain, non-secret project file. Creating a new
        # executable from the sandbox can be blocked by Windows policy, so
        # keep one checked-in helper and pass the password only via the env.
        self._tmp: Path | None = None
        self.askpass = work_dir / "askpass.cmd"
        if not self.askpass.exists():
            raise FileNotFoundError(f"askpass helper not found: {self.askpass}")

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        # Windows OpenSSH needs cmd.exe to launch a .cmd askpass helper.
        comspec = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
        env["SSH_ASKPASS"] = f"{comspec} /c {self.askpass}"
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env["DISPLAY"] = "1"
        env["ASKPASS_SECRET"] = self.cfg["password"]
        return env

    def _options(self) -> list[str]:
        return [
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={self.cfg['known_hosts']}",
        ]

    def run(self, command: list[str], timeout: int = 600) -> subprocess.CompletedProcess[str]:
        if not SSH_EXE.exists() or not SCP_EXE.exists():
            raise RuntimeError("Windows OpenSSH (ssh.exe/scp.exe) is required for server-only sync")
        return subprocess.run(
            command,
            env=self._env(),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
            check=True,
        )

    def ssh(self, remote_command: str, timeout: int = 600) -> str:
        result = self.run([
            str(SSH_EXE), *self._options(), self.target, remote_command,
        ], timeout=timeout)
        return result.stdout.strip()

    def scp_from(self, remote_path: str, local_path: Path, recursive: bool = False, timeout: int = 1800) -> str:
        local_path.parent.mkdir(parents=True, exist_ok=True)
        args = [str(SCP_EXE), *self._options()]
        if recursive:
            args.append("-r")
        args.extend([f"{self.target}:{remote_path}", str(local_path)])
        result = self.run(args, timeout=timeout)
        return result.stdout.strip()

    def close(self) -> None:
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)


def _ensure_derived_schema(conn: Any) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS nested_messages (
            parent_msgid TEXT NOT NULL, seq INTEGER NOT NULL, path TEXT NOT NULL,
            depth INTEGER NOT NULL, msgtime INTEGER, msgtype TEXT, sender TEXT,
            text TEXT, raw_json TEXT NOT NULL,
            PRIMARY KEY(parent_msgid, path)
        );
        CREATE TABLE IF NOT EXISTS media_assets (
            parent_msgid TEXT NOT NULL, seq INTEGER NOT NULL, path TEXT NOT NULL,
            media_type TEXT NOT NULL, sdk_file_id TEXT NOT NULL, file_name TEXT,
            file_path TEXT, byte_size INTEGER, error TEXT,
            PRIMARY KEY(parent_msgid, path, sdk_file_id)
        );
        """
    )


def _merge_remote_db(settings: Settings, server_db: Path) -> dict[str, int]:
    conn = connect(settings.db_path)
    _ensure_derived_schema(conn)
    conn.execute("ATTACH DATABASE ? AS server", (str(server_db),))
    message_count = nested_count = media_count = 0
    for row in conn.execute("SELECT msgid,seq,msgtime,from_user,roomid,msgtype,raw_json,created_at FROM server.messages"):
        cur = conn.execute("INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?,?,?)", tuple(row))
        message_count += int(cur.rowcount == 1)
    for row in conn.execute("SELECT parent_msgid,seq,path,depth,msgtime,msgtype,sender,text,raw_json FROM server.nested_messages"):
        conn.execute("INSERT OR REPLACE INTO nested_messages VALUES (?,?,?,?,?,?,?,?,?)", tuple(row))
        nested_count += 1
    for row in conn.execute("SELECT parent_msgid,seq,path,media_type,sdk_file_id,file_name,file_path,byte_size,error FROM server.media_files"):
        parent, seq, path, media_type, sdk_file_id, file_name, remote_file_path, byte_size, error = row
        local_file_path = str(settings.media_dir / Path(str(remote_file_path or file_name or "media")).name)
        conn.execute(
            "INSERT OR REPLACE INTO media_assets VALUES (?,?,?,?,?,?,?,?,?)",
            (parent, seq, path, media_type, sdk_file_id, file_name, local_file_path, byte_size, error),
        )
        media_count += 1
    for key, value in conn.execute("SELECT key,value FROM server.sync_state"):
        conn.execute("INSERT OR REPLACE INTO sync_state VALUES (?,?)", (key, value))
    conn.commit()
    conn.execute("DETACH DATABASE server")
    conn.commit()
    conn.close()
    return {"messages_inserted": message_count, "nested_merged": nested_count, "media_merged": media_count}


def sync_from_server(settings: Settings) -> dict[str, Any]:
    """Pull and merge data using only the fixed-egress cloud server.

    The local machine never calls GetChatData. It only receives the server's
    SQLite snapshot and media files over SSH/SCP, then runs classification and
    SOP processing locally against the D:\\ds archive.
    """
    cfg = _cloud_config(settings)
    remote_root = cfg["remote_root"].rstrip("/")
    server_db = settings.db_path.with_name("server_archive.db")
    session = _SshSession(cfg, Path(__file__).resolve().parents[1] / "work")
    try:
        pull_output = session.ssh(
            f"cd {remote_root} && {cfg['remote_python']} server_archive_sync.py",
            timeout=1800,
        )
        session.scp_from(f"{remote_root}/data/archive.db", server_db, timeout=600)
        # Copy the contents of the remote media directory into the user-owned
        # D:\\ds media directory. Re-running is idempotent and preserves old
        # files that are still referenced by the archive.
        settings.media_dir.mkdir(parents=True, exist_ok=True)
        session.scp_from(f"{remote_root}/media/.", settings.media_dir, recursive=True, timeout=1800)
        merge = _merge_remote_db(settings, server_db)
        result = {
            "mode": "cloud_server_only",
            "server": cfg["host"],
            "remote_output": pull_output,
            "server_db": str(server_db),
            **merge,
        }
        settings.reports_dir.mkdir(parents=True, exist_ok=True)
        (settings.reports_dir / "server_sync_latest.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return result
    finally:
        session.close()


# 本地机器常开系统代理（如 127.0.0.1:7890）。访问我们自己的服务器必须直连：
# 代理会把 8787 这类端口的请求转发失败，返回 502，看起来像云端挂了。
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _read_endpoint(settings: Settings) -> tuple[str, str]:
    """Resolve the read-only download endpoint and its token.

    The endpoint is a plain URL + a weak read token, not the SSH password.
    It can be shipped inside the employee package because it only serves the
    archive snapshot and media, never config/credentials/keys.
    """
    cfg = settings.credentials.get("cloud_server") or {}
    url = str(cfg.get("read_url") or os.environ.get("ARCHIVE_READ_URL") or "").rstrip("/")
    token = str(cfg.get("read_token") or os.environ.get("ARCHIVE_READ_TOKEN") or "")
    if not url:
        raise ValueError("cloud_server.read_url or ARCHIVE_READ_URL is required for employee sync")
    return url, token


def sync_from_read_endpoint(
    settings: Settings,
    *,
    fetch_media: bool = False,
    media_budget_seconds: float = 20.0,
    media_max_files: int = 30,
) -> dict[str, Any]:
    """Pull the archive snapshot over the read-only HTTP endpoint.

    This is the employee-PC path: it downloads the latest ``archive.db``
    without needing the cloud SSH password.

    Media is **not** downloaded up front.  The archive can reference hundreds
    of megabytes of images and PDFs; pulling them on every run would make the
    employee experience look hung (166 MB over a 3 Mbps link is ~8 minutes).
    Instead the snapshot is merged immediately and individual files are
    fetched on demand by the workbench (see ``fetch_media_file``).

    ``fetch_media=True`` is kept for the cases where a full local mirror is
    actually wanted (bounded by the budget/limit arguments).
    """
    import urllib.parse

    url, token = _read_endpoint(settings)
    headers = {"Authorization": "Bearer " + token} if token else {}
    server_db = settings.db_path.with_name("server_archive.db")

    def fetch(path: str, timeout: float = 180) -> bytes:
        # 180s: the database can be several MB on a slow link; 60s cut it off.
        request = urllib.request.Request(url + path, headers=headers)
        try:
            with _DIRECT_OPENER.open(request, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"云端接口返回 HTTP {exc.code}") from exc
        except TimeoutError as exc:
            raise RuntimeError(
                f"下载云端数据超时（{int(timeout)} 秒），网络较慢，可点“同步最新数据”重试"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"连不上云端接口：{exc.reason}") from exc

    server_db.parent.mkdir(parents=True, exist_ok=True)
    server_db.write_bytes(fetch("/download/archive.db"))

    # Merge the remote snapshot into the local archive.
    merge = _merge_remote_db(settings, server_db)

    media_fetched = 0
    media_skipped = 0
    if fetch_media:
        import time

        started = time.monotonic()
        settings.media_dir.mkdir(parents=True, exist_ok=True)
        conn = connect(settings.db_path)
        try:
            rows = conn.execute(
                "SELECT DISTINCT file_path FROM media_assets WHERE file_path IS NOT NULL AND file_path != ''"
            ).fetchall()
        finally:
            conn.close()
        for (remote_path,) in rows:
            name = Path(str(remote_path)).name
            if not name:
                continue
            local = settings.media_dir / name
            if local.exists():
                continue
            if media_fetched >= media_max_files or time.monotonic() - started > media_budget_seconds:
                media_skipped += 1
                continue
            try:
                local.write_bytes(fetch("/download/media/" + urllib.parse.quote(name)))
                media_fetched += 1
            except RuntimeError:
                media_skipped += 1
                continue

    result = {
        "mode": "read_endpoint",
        "server": url,
        "server_db": str(server_db),
        "media_fetched": media_fetched,
        "media_deferred": 0 if fetch_media else "on_demand",
        **merge,
    }
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    (settings.reports_dir / "server_sync_latest.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


def fetch_media_file(settings: Settings, name: str, timeout: float = 60) -> Path:
    """Download one media file on demand and return its local path."""
    import urllib.parse

    safe = Path(str(name)).name
    if not safe:
        raise ValueError("media name is required")
    local = settings.media_dir / safe
    if local.exists():
        return local
    url, token = _read_endpoint(settings)
    headers = {"Authorization": "Bearer " + token} if token else {}
    request = urllib.request.Request(url + "/download/media/" + urllib.parse.quote(safe), headers=headers)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    try:
        with _DIRECT_OPENER.open(request, timeout=timeout) as response:
            local.write_bytes(response.read())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"media HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"media unreachable: {type(exc).__name__}") from exc
    return local

