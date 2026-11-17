from __future__ import annotations

"""Media path relocation.

The archive database stores absolute paths of the machine that collected the
media (``D:\\ds\\data\\media\\...``).  On another computer those paths point
nowhere, and probing them can block for a long time on a network share.

This module rewrites such a path to the local media folder, looking the
file up by its base name.  When the file is not present locally the path is
returned as an empty string, which tells the callers to skip the file
instead of trying to read a dead path.
"""

from pathlib import Path
from typing import Any

# Names of the media files are prefixed with the owning message id, e.g.
# "14_57777378110139361425_5134006596759_0.pdf", which is unique enough to
# identify a file inside one media folder.


def relocate_media_path(path: str | Path, media_dir: str | Path) -> str:
    """Return the local path of a media file, or "" when it is not available."""
    raw = str(path or "").strip()
    if not raw:
        return ""
    root = Path(media_dir)
    candidate = Path(raw)

    # A path that already lives in the local media folder is used as is.
    if candidate.is_absolute():
        try:
            candidate.relative_to(root.resolve())
            if candidate.exists():
                return str(candidate)
        except (ValueError, OSError):
            pass

    # The original archive can store Windows paths while this process runs on Linux.
    name = raw.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if name in {"", ".", ".."}:
        return ""

    # The file may sit directly in the media folder or in a per-message
    # subfolder, so both are tried.
    for option in (root / name, root / name.lstrip("_")):
        if option.exists():
            return str(option)
    try:
        matches = [item for item in root.rglob("*") if item.name == name and item.is_file()]
    except OSError:
        matches = []
    if matches:
        return str(matches[0])

    # Nothing local: signal "unavailable" instead of returning a dead path.
    return ""


def relocate_media_records(records: list[dict[str, Any]], media_dir: str | Path) -> int:
    """Relocate ``file_path`` on every record; returns how many were resolved.

    The original path is kept in ``original_file_path`` so the report can
    still show where the file came from on the collecting machine.
    """
    resolved = 0
    for record in records:
        if "file_path" not in record:
            continue
        raw = str(record.get("file_path") or "")
        local = relocate_media_path(raw, media_dir)
        if raw and not record.get("original_file_path"):
            record["original_file_path"] = raw
        record["file_path"] = local
        if local:
            resolved += 1
    return resolved
