"""Initialize, export and restore a portable local workbench snapshot."""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import shutil
import sqlite3
import stat
import tempfile
import zipfile

from agent.collector_schema import SCHEMA as ARCHIVE_SCHEMA
from agent.team_store import Store, hash_password, now


FORMAT = "wecom-local-state"
PARTS_FORMAT = "wecom-local-state-parts"
VERSION = 1
DIRECTORIES = ("config", "data", "media", "reports", "logs", "recovery")
CONFIG_FILES = {
    "participants.json", "groups.json", "member_names.json",
    "kdocs_field_map.json", "kdocs_tables.json", "ota_schema.json", "sop_steps.yaml",
}
EXCLUDED_NAMES = {
    "collector-status.json", "netdisk-check.json", "local-login.json", "role-logins.json",
    "credentials.json", "credentials.local.json", "egress.json", ".env",
}
SECRET_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".enc"}
ALREADY_COMPRESSED = {".zip", ".rar", ".7z", ".gz", ".xlsx", ".docx", ".jpg", ".png", ".mp4"}
ACCOUNT_ROLES = (("admin", "管理员"), ("data", "数据"), ("operations", "运营"), ("developer", "开发"))
JSON_COLUMNS = {"file_audit"}


def _json_write(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _safe_name(name: str) -> str:
    path = PurePosixPath(name)
    if not name or "\\" in name or "\x00" in name or path.is_absolute():
        raise ValueError("Archive contains an unsafe path")
    if any(part in {"", ".", ".."} or ":" in part for part in name.split("/")):
        raise ValueError("Archive contains an unsafe path")
    reserved = {"con", "prn", "aux", "nul", *[f"com{i}" for i in range(1, 10)], *[f"lpt{i}" for i in range(1, 10)]}
    if any(part.endswith((".", " ")) or part.split(".")[0].casefold() in reserved for part in path.parts):
        raise ValueError("Archive contains a path incompatible with Windows")
    if path.parts[0] not in {*DIRECTORIES, "history-coverage.json"}:
        raise ValueError("Archive contains an unexpected top-level path")
    return path.as_posix()


def _excluded(path: Path) -> bool:
    name = path.name.lower()
    return (
        name in EXCLUDED_NAMES or path.suffix.lower() in SECRET_SUFFIXES
        or name.startswith((".env.", "credentials.", "id_rsa", "id_ed25519", "netdisk.credentials"))
        or name.endswith(("-wal", "-shm", "-journal"))
        or any(part.lower() in {"__pycache__", "collector", "logs", "secrets"} for part in path.parts)
    )


def _check_destination(state: Path) -> None:
    state = state.absolute()
    if state.is_symlink() or (state.exists() and (not state.is_dir() or any(state.iterdir()))):
        raise ValueError("Destination must be absent or empty; existing data was preserved")


@contextmanager
def _destination(state: Path):
    state = state.absolute()
    _check_destination(state)
    state.parent.mkdir(parents=True, exist_ok=True)
    lock = state.with_name(state.name + ".setup.lock")
    descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    temporary = Path(tempfile.mkdtemp(prefix=".workbench-", dir=state.parent))
    try:
        for directory in DIRECTORIES:
            (temporary / directory).mkdir()
        yield temporary
        _runtime_permissions(temporary)
        if state.exists():
            state.rmdir()
        temporary.rename(state)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
        lock.unlink(missing_ok=True)


def _runtime_permissions(root: Path) -> None:
    """The Docker setup stage runs as root, the application as uid 65532."""
    if os.name == "posix" and os.geteuid() == 0:
        for path in [root, *root.rglob("*")]:
            os.chown(path, 65532, 65532)
            path.chmod(0o755 if path.is_dir() else 0o644)
        for name in ("local-login.json", "role-logins.json"):
            (root / name).chmod(0o600)


def _fresh_accounts(root: Path) -> None:
    store = Store(root / "data" / "team.db")
    accounts = []
    with store._conn() as conn:
        conn.execute("DELETE FROM sessions")
        for role, label in ACCOUNT_ROLES:
            user = conn.execute(
                "SELECT id,username FROM users WHERE role=? ORDER BY CASE WHEN username=? THEN 0 ELSE 1 END,id LIMIT 1",
                (role, role),
            ).fetchone()
            password = secrets.token_urlsafe(12)
            salt = secrets.token_hex(16)
            if user:
                username = user["username"]
                conn.execute(
                    "UPDATE users SET password_hash=?,salt=?,status='active',last_login=NULL WHERE id=?",
                    (hash_password(password, salt), salt, user["id"]),
                )
            else:
                username = role
                while conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                    username = "local-" + username
                conn.execute(
                    "INSERT INTO users(username,display_name,password_hash,salt,role,status,created_at,approved_at,approved_by) "
                    "VALUES(?,?,?,?,?,'active',?,?,'local-setup')",
                    (username, label, hash_password(password, salt), salt, role, now(), now()),
                )
            accounts.append({"username": username, "password": password, "role": role, "display_name": label})
    _json_write(root / "local-login.json", accounts[0])
    _json_write(root / "role-logins.json", {"accounts": accounts[1:]})


def initialize(state: Path) -> dict:
    with _destination(state) as staging:
        _json_write(staging / "config" / "credentials.local.json", {})
        _json_write(staging / "config" / "participants.json", {
            "current_user": {"id": "", "name": "", "aliases": [], "role": "employee"},
            "employees": [], "suppliers": [],
        })
        with closing(sqlite3.connect(staging / "data" / "archive.db")) as conn:
            conn.executescript(ARCHIVE_SCHEMA)
        _fresh_accounts(staging)
    return {"state": str(state.absolute()), "initialized": True, "accounts": "role-logins.json"}


def _media_path(value: str, media_files: dict[str, list[str]]) -> str:
    normalized = value.replace("\\", "/")
    if "/media/" in normalized.lower():
        offset = normalized.lower().rfind("/media/") + len("/media/")
        relative = normalized[offset:]
        if relative and all(part not in {".", "..", ""} for part in relative.split("/")):
            return "/state/media/" + relative
    choices = media_files.get(PurePosixPath(normalized).name, [])
    if len(choices) == 1:
        return "/state/media/" + choices[0]
    return value


def _portable_json(value: object, media_files: dict[str, list[str]]) -> object:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            filesystem_value = key in {"file_path", "local_path", "disk_path", "attachment_path"}
            if key in {"path", "source"} and isinstance(item, str):
                normalized = item.replace("\\", "/")
                absolute = normalized.startswith("/") or (
                    len(normalized) > 2 and normalized[0].isalpha() and normalized[1:3] == ":/"
                )
                # These keys also hold logical message paths and evidence text.
                # Rebase only unambiguous absolute media filesystem locations.
                filesystem_value = absolute and "/media/" in normalized.lower()
            result[key] = _media_path(item, media_files) if filesystem_value and isinstance(item, str) else _portable_json(item, media_files)
        return result
    if isinstance(value, list):
        return [_portable_json(item, media_files) for item in value]
    return value


def _sanitize_database(path: Path, media_files: dict[str, list[str]]) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA secure_delete=ON")
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        if "sessions" in tables:
            conn.execute("DELETE FROM sessions")
        if "users" in tables:
            fields = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
            if {"password_hash", "salt"}.issubset(fields):
                conn.execute("UPDATE users SET password_hash=?,salt=?", (secrets.token_hex(32), secrets.token_hex(16)))
        for table in tables:
            quoted_table = '"' + table.replace('"', '""') + '"'
            fields = [row[1] for row in conn.execute(f"PRAGMA table_info({quoted_table})")]
            columns = [name for name in fields if name in {"file_path", "local_path", *JSON_COLUMNS} or name.endswith("_json") and name != "raw_json"]
            for column in columns:
                quoted_column = '"' + column.replace('"', '""') + '"'
                for rowid, value in conn.execute(f"SELECT rowid,{quoted_column} FROM {quoted_table} WHERE {quoted_column} IS NOT NULL").fetchall():
                    if not isinstance(value, str):
                        continue
                    if column.endswith("_json") or column in JSON_COLUMNS:
                        try:
                            original = json.loads(value)
                        except (ValueError, TypeError):
                            continue
                        updated = _portable_json(original, media_files)
                        replacement = json.dumps(updated, ensure_ascii=False) if updated != original else value
                    else:
                        replacement = _media_path(value, media_files)
                    if replacement != value:
                        conn.execute(f"UPDATE {quoted_table} SET {quoted_column}=? WHERE rowid=?", (replacement, rowid))
        conn.commit()
        conn.execute("VACUUM")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Snapshot database integrity check failed")


def _sources(state: Path) -> list[tuple[str, Path]]:
    result = []
    for directory in ("config", "data", "media", "reports", "recovery"):
        for path in sorted((state / directory).rglob("*")):
            if path.is_symlink():
                raise ValueError("Snapshot source contains a symbolic link")
            if not path.is_file() or _excluded(path.relative_to(state)):
                continue
            if directory == "config" and (path.parent != state / "config" or path.name not in CONFIG_FILES):
                continue
            result.append((path.relative_to(state).as_posix(), path))
    coverage = state / "history-coverage.json"
    if coverage.is_file() and not coverage.is_symlink():
        result.append((coverage.name, coverage))
    return result


def _media_warnings(sources: list[tuple[str, Path]]) -> list[dict]:
    warnings = []
    for name, path in sources:
        if name.startswith("media/") and path.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(path) as archive:
                    archive.infolist()
            except (OSError, zipfile.BadZipFile):
                warnings.append({"path": name, "issue": "zip_directory_unreadable", "preserved": True})
    return warnings


def export_snapshot(state: Path, output: Path) -> dict:
    state = state.resolve(strict=True)
    output = output.absolute()
    if output.is_relative_to(state):
        raise ValueError("Write the export outside the source state directory")
    if output.exists():
        raise FileExistsError("Archive already exists")
    for name in ("archive.db", "team.db"):
        if not (state / "data" / name).is_file():
            raise FileNotFoundError("Missing required database: " + name)
    if not (state / "config" / "participants.json").is_file():
        raise FileNotFoundError("Missing participants configuration")
    sources = _sources(state)
    media_files: dict[str, list[str]] = {}
    for name, _ in sources:
        if name.startswith("media/"):
            media_files.setdefault(PurePosixPath(name).name, []).append(name[len("media/"):])
    output.parent.mkdir(parents=True, exist_ok=True)
    manifest = {
        "format": FORMAT, "version": VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "files": [], "warnings": _media_warnings(sources),
    }
    with tempfile.TemporaryDirectory(prefix=".snapshot-", dir=output.parent) as temporary:
        staging = Path(temporary)
        archive_path = staging / "history.zip"
        credentials = staging / "credentials.local.json"
        _json_write(credentials, {})
        sources.append(("config/credentials.local.json", credentials))
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
            for name, source in sources:
                if source.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
                    snapshot = staging / (hashlib.sha256(name.encode()).hexdigest() + ".db")
                    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=60)) as origin:
                        with closing(sqlite3.connect(snapshot)) as destination:
                            origin.backup(destination)
                    _sanitize_database(snapshot, media_files)
                    source = snapshot
                elif name.startswith("reports/") and source.suffix.lower() == ".json":
                    original = json.loads(source.read_text(encoding="utf-8-sig"))
                    report = staging / (hashlib.sha256(name.encode()).hexdigest() + ".json")
                    _json_write(report, _portable_json(original, media_files))
                    source = report
                digest = hashlib.sha256()
                size = 0
                info = zipfile.ZipInfo(name)
                info.compress_type = zipfile.ZIP_STORED if source.suffix.lower() in ALREADY_COMPRESSED else zipfile.ZIP_DEFLATED
                with source.open("rb") as reader, archive.open(info, "w", force_zip64=True) as writer:
                    while chunk := reader.read(1024 * 1024):
                        writer.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                manifest["files"].append({"path": name, "size": size, "sha256": digest.hexdigest()})
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        # Reserve the destination exclusively, then publish a complete ZIP.
        # This also works on Windows filesystems without hard-link support.
        with output.open("xb"):
            pass
        try:
            os.replace(archive_path, output)
        except OSError:
            output.unlink(missing_ok=True)
            raise
    return {"archive": str(output), "files": len(manifest["files"]), "bytes": output.stat().st_size}


def _part_name(value: object) -> str:
    if not isinstance(value, str) or "/" in value or "\\" in value:
        raise ValueError("Multipart file names must be safe basenames")
    _safe_name("media/" + value)
    return value


def _positive_size(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError("Multipart sizes must be positive integers")
    return value


def _sha256_value(value: object) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdefABCDEF" for char in value):
        raise ValueError("Multipart SHA256 value is invalid")
    return value.lower()


@contextmanager
def _restore_archive(archive_path: Path):
    """Resolve a ZIP or verify and assemble ordered release parts on local temp storage."""
    if archive_path.suffix.lower() != ".json":
        yield archive_path
        return
    if archive_path.is_symlink():
        raise ValueError("Multipart manifest must not be a symbolic link")
    manifest = json.loads(archive_path.read_text(encoding="utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("format") != PARTS_FORMAT or manifest.get("version") != VERSION:
        raise ValueError("Unsupported multipart snapshot format")
    archive = manifest.get("archive")
    if not isinstance(archive, dict):
        raise ValueError("Multipart archive description is missing")
    archive_name = _part_name(archive.get("name"))
    archive_size = _positive_size(archive.get("size"))
    archive_digest = _sha256_value(archive.get("sha256"))
    parts = manifest.get("parts")
    if not isinstance(parts, list) or not parts:
        raise ValueError("Multipart snapshot has no parts")
    entries = []
    names = set()
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError("Multipart part description is invalid")
        name = _part_name(part.get("name"))
        if name.casefold() in names or name.casefold() in {archive_name.casefold(), archive_path.name.casefold()}:
            raise ValueError("Multipart snapshot contains duplicate or conflicting names")
        names.add(name.casefold())
        size = _positive_size(part.get("size"))
        digest = _sha256_value(part.get("sha256"))
        source = archive_path.parent / name
        if source.is_symlink() or not source.is_file():
            raise ValueError("Multipart snapshot part is missing or is a symbolic link: " + name)
        if source.stat().st_size != size:
            raise ValueError("Multipart snapshot part size mismatch: " + name)
        entries.append((source, size, digest))
    if sum(size for _, size, _ in entries) != archive_size:
        raise ValueError("Multipart sizes do not add up to the archive size")
    # /backup is mounted read-only. Never assemble alongside the downloaded parts.
    with tempfile.TemporaryDirectory(prefix=".portable-archive-") as temporary:
        assembled = Path(temporary) / archive_name
        whole_digest = hashlib.sha256()
        total_size = 0
        with assembled.open("xb") as writer:
            for source, expected_size, expected_digest in entries:
                part_digest = hashlib.sha256()
                part_size = 0
                with source.open("rb") as reader:
                    while chunk := reader.read(1024 * 1024):
                        writer.write(chunk)
                        whole_digest.update(chunk)
                        part_digest.update(chunk)
                        part_size += len(chunk)
                if part_size != expected_size or part_digest.hexdigest() != expected_digest:
                    raise ValueError("Multipart snapshot checksum mismatch: " + source.name)
                total_size += part_size
        if total_size != archive_size or whole_digest.hexdigest() != archive_digest:
            raise ValueError("Multipart archive SHA256 mismatch")
        yield assembled


def restore_snapshot(archive_path: Path, state: Path) -> dict:
    # Reject an occupied destination before reading or assembling large release parts.
    _check_destination(state)
    with _restore_archive(archive_path) as archive:
        return _restore_zip(archive, state)


def _restore_zip(archive_path: Path, state: Path) -> dict:
    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
        if len(names) != len(set(name.casefold() for name in names)) or names.count("manifest.json") != 1:
            raise ValueError("Archive contains duplicate entries or has no manifest")
        manifest = json.loads(archive.read("manifest.json"))
        if manifest.get("format") != FORMAT or manifest.get("version") != VERSION:
            raise ValueError("Unsupported snapshot format")
        entries = manifest.get("files")
        if not isinstance(entries, list):
            raise ValueError("Invalid snapshot manifest")
        expected = {_safe_name(item["path"]): item for item in entries}
        if len(expected) != len(entries) or set(names) != {*expected, "manifest.json"}:
            raise ValueError("Snapshot inventory does not match manifest")
        required = {"data/archive.db", "data/team.db", "config/credentials.local.json", "config/participants.json"}
        if not required.issubset(expected):
            raise ValueError("Snapshot is missing required state files")
        for name, item in expected.items():
            info = archive.getinfo(name)
            if info.is_dir() or stat.S_ISLNK(info.external_attr >> 16) or info.file_size != item.get("size"):
                raise ValueError("Snapshot entry type or size does not match manifest")
            if _excluded(Path(name)) and name != "config/credentials.local.json":
                raise ValueError("Snapshot contains a private runtime file")
        with _destination(state) as staging:
            for name, item in expected.items():
                target = staging / name
                target.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with archive.open(name) as reader, target.open("xb") as writer:
                    while chunk := reader.read(1024 * 1024):
                        digest.update(chunk)
                        writer.write(chunk)
                if digest.hexdigest() != item["sha256"]:
                    raise ValueError("Snapshot checksum mismatch: " + name)
            _json_write(staging / "config" / "credentials.local.json", {})
            media_files: dict[str, list[str]] = {}
            for path in (staging / "media").rglob("*"):
                if path.is_file():
                    media_files.setdefault(path.name, []).append(path.relative_to(staging / "media").as_posix())
            for directory in ("data", "recovery"):
                for database in (staging / directory).rglob("*"):
                    if database.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
                        _sanitize_database(database, media_files)
            _fresh_accounts(staging)
    return {"state": str(state.absolute()), "restored": True, "files": len(expected), "accounts": "role-logins.json"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "export", "restore"):
        subparser = commands.add_parser(command)
        subparser.add_argument("--state", required=True, type=Path)
        if command == "export":
            subparser.add_argument("--output", required=True, type=Path)
        if command == "restore":
            subparser.add_argument("--archive", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.command == "init":
            result = initialize(args.state)
        elif args.command == "export":
            result = export_snapshot(args.state, args.output)
        else:
            result = restore_snapshot(args.archive, args.state)
    except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile, KeyError, TypeError) as error:
        parser.exit(1, f"Local setup failed ({type(error).__name__}): {error}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
