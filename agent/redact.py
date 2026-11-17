from __future__ import annotations

"""Secret redaction for anything that leaves the machine.

The archive database stores raw chat messages, and at least one colleague
pasted a real credential into a chat.  Any report or database copy built
from it would carry that credential out of the building.

The values to mask are never written into this source file -- hard-coding
them here would turn the redaction module itself into a leak, because the
module ships inside the employee package.  Instead the known secrets are
read at runtime from two places:

1. ``config/credentials.local.json`` -- every secret-shaped field of the
   live configuration (wecom secret, callback token, encoding aes key,
   ssh password, ...);
2. ``config/leaked_secrets.local.txt`` -- an optional local-only list of
   values that were pasted into chat at some point and have since been
   rotated out of the live configuration.  It is git-ignored and never
   packaged.
"""

import os
import sqlite3
from pathlib import Path
from typing import Any, Iterable

MARKER = "***已脱敏***"

# Credential fields whose values are secrets.  Public identifiers such as
# corpid or host are not secrets and stay readable.
SECRET_FIELD_NAMES = {
    "secret",
    "encoding_aes_key",
    "ssh_password",
    "password",
    "token",
    "private_key",
    "api_key",
    "apikey",
}

# Values shorter than this are too collision-prone to blanket-replace.
MIN_SECRET_LENGTH = 12

# Optional local-only list of already-rotated secrets that were pasted into
# chat history.  Never packaged, never committed.  One value per line.
LEAKED_SECRETS_FILENAME = "leaked_secrets.local.txt"


def load_leaked_secrets(data_home: Path | str | None = None) -> list[str]:
    """Read the local-only list of already-rotated secret values."""
    if data_home is None:
        data_home = os.environ.get("AGENT_HOME", "")
    if not data_home:
        return []
    path = Path(data_home) / "config" / LEAKED_SECRETS_FILENAME
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    values = []
    for line in text.splitlines():
        item = line.strip()
        if item and not item.startswith("#") and len(item) >= MIN_SECRET_LENGTH:
            values.append(item)
    return values


def _collect(node: Any, out: set[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if str(key).lower() in SECRET_FIELD_NAMES and isinstance(value, str):
                if len(value) >= MIN_SECRET_LENGTH:
                    out.add(value)
            else:
                _collect(value, out)
    elif isinstance(node, list):
        for item in node:
            _collect(item, out)


def secret_values(
    credentials: dict[str, Any] | None = None,
    data_home: Path | str | None = None,
) -> list[str]:
    """All literal secret values known to the project.

    Combines the secret-shaped fields of the live configuration with the
    local-only list of values that were already rotated out of it.
    """
    found: set[str] = set()
    if credentials:
        _collect(credentials, found)
    found.update(load_leaked_secrets(data_home))
    return sorted((item for item in found if len(item) >= MIN_SECRET_LENGTH), key=len, reverse=True)


def redact_text(text: str, secrets: Iterable[str]) -> str:
    if not text:
        return text
    result = text
    for secret in secrets:
        if secret and secret in result:
            result = result.replace(secret, MARKER)
    return result


def redact_payload(value: Any, secrets: Iterable[str]) -> Any:
    """Recursively redact strings inside a JSON-compatible structure."""
    secret_list = list(secrets)
    if isinstance(value, str):
        return redact_text(value, secret_list)
    if isinstance(value, dict):
        return {key: redact_payload(item, secret_list) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_payload(item, secret_list) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_payload(item, secret_list) for item in value)
    return value


def redact_text_file(path: Path, secrets: Iterable[str]) -> bool:
    """Redact a UTF-8 text file in place.  Returns True when changed."""
    target = Path(path)
    if not target.exists():
        return False
    try:
        original = target.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return False
    updated = redact_text(original, secrets)
    if updated == original:
        return False
    target.write_text(updated, encoding="utf-8")
    return True


def redact_database(path: Path, secrets: Iterable[str]) -> int:
    """Redact secrets inside every text column of a SQLite database.

    Returns the number of cells changed.
    """
    target = Path(path)
    if not target.exists():
        return 0
    secret_list = [item for item in secrets if item]
    if not secret_list:
        return 0
    changed = 0
    conn = sqlite3.connect(str(target))
    try:
        conn.row_factory = sqlite3.Row
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )]
        for table in tables:
            try:
                columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
            except sqlite3.DatabaseError:
                continue
            if not columns:
                continue
            text_columns = []
            for column in columns:
                try:
                    rows = conn.execute(
                        f'SELECT "{column}" FROM "{table}" WHERE typeof("{column}") IN (?,?) LIMIT 1',
                        ("text", "blob"),
                    ).fetchone()
                except sqlite3.DatabaseError:
                    rows = None
                if rows is not None:
                    text_columns.append(column)
            for column in text_columns:
                try:
                    rows = conn.execute(f'SELECT rowid, "{column}" FROM "{table}"').fetchall()
                except sqlite3.DatabaseError:
                    continue
                for row in rows:
                    value = row[1]
                    if not isinstance(value, str):
                        continue
                    updated = redact_text(value, secret_list)
                    if updated != value:
                        conn.execute(
                            f'UPDATE "{table}" SET "{column}"=? WHERE rowid=?',
                            (updated, row[0]),
                        )
                        changed += 1
        conn.commit()
        # Rewriting rows leaves the old bytes in SQLite free pages, so a
        # plain UPDATE is not enough -- the file would still contain the
        # secret.  VACUUM rebuilds the database and drops those pages.
        try:
            conn.execute("VACUUM")
        except sqlite3.DatabaseError:
            pass
    finally:
        conn.close()
    return changed


def redact_workbook(path: Path, secrets: Iterable[str]) -> int:
    """Redact secrets inside every cell of an .xlsx workbook."""
    target = Path(path)
    if not target.exists():
        return 0
    secret_list = [item for item in secrets if item]
    if not secret_list:
        return 0
    try:
        import openpyxl
    except ImportError:
        return 0
    changed = 0
    try:
        workbook = openpyxl.load_workbook(target)
    except Exception:
        return 0
    for sheet in workbook.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str):
                    updated = redact_text(cell.value, secret_list)
                    if updated != cell.value:
                        cell.value = updated
                        changed += 1
    if changed:
        workbook.save(target)
    return changed
