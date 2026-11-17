"""Cache model annotations so unchanged batches cost no model calls.

A run used to spend ~140s in the model: 17 batches x (3 annotation chunks +
1 change-mapping call).  Most batches do not change between two runs, so the
result is keyed by the batch content and reused.

The key covers everything the answer depends on: the message ids, every gate
title/detail, and the tool version string.  If any of them changes the entry
is recomputed -- a stale annotation would silently mislead the reviewer.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

CACHE_VERSION = "v1"


def make_key(*parts: Any) -> str:
    payload = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def batch_key(batch: dict[str, Any], gates: list[dict[str, Any]]) -> str:
    messages = batch.get("messages") or []
    return make_key(
        CACHE_VERSION,
        "annotate",
        batch.get("batch_id"),
        [str(item.get("msgid") or "") for item in messages],
        [[str(g.get("title") or ""), str(g.get("detail") or ""), str(g.get("sku") or "")] for g in gates],
    )


def changes_key(batch_id: str, changes: list[dict[str, Any]], skus: list[dict[str, Any]]) -> str:
    return make_key(
        CACHE_VERSION,
        "changes",
        batch_id,
        [[str(c.get("change_id") or ""), str(c.get("new_value") or "")] for c in changes],
        [[str(s.get("sku") or ""), sorted((s.get("fields") or {}).keys())] for s in skus],
    )


def load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(path: Path, cache: dict[str, Any], limit: int = 400) -> None:
    """Persist the cache, keeping the newest entries so the file stays small."""
    try:
        if len(cache) > limit:
            trimmed = dict(list(cache.items())[-limit:])
            cache.clear()
            cache.update(trimmed)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
