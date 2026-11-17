from __future__ import annotations

"""Fast, cached PDF text extraction.

``pypdf`` text extraction is the single slowest part of the 13-step run: a
vector-heavy manual can spend tens of seconds parsing content streams that
carry no readable text at all.  Three things make it bearable:

* a page cap -- only the pages that actually matter are parsed;
* an in-process cache -- the same PDF is inspected by several rules and the
  same manual is planned again by the naming rules; parsing it once is
  enough;
* a shared extraction -- the 5-page sample used by the rules and the longer
  scan used by the naming rules come from the same cached extraction.

The cache is keyed by file identity (path + mtime + size), so editing a PDF
invalidates it automatically.
"""

import hashlib
import time
from pathlib import Path
from typing import Any

# Hard cap on how many pages one file may contribute.
MAX_PAGES = 60

# Page count used by the rule checks ("does the first pages contain Chinese").
RULE_PAGES = 5

# Wall-clock budget for extracting one file.  A vector-heavy manual can burn
# seconds on a single page whose content stream carries no readable text.
# When the budget is exhausted the remaining pages are left unparsed and the
# caller reports the document as needing a manual check.
TIME_BUDGET_SECONDS = 8.0

_CACHE: dict[str, dict[str, Any]] = {}


def _identity(path: str | Path) -> str:
    """Cache key for a PDF.

    The same document can appear under several paths (the original on the
    netdisk, a copy in the naming staging folder, ...).  Keying by content
    hash lets all of them share one extraction.  Only the head of the file is
    hashed -- reading a few kilobytes is far cheaper than parsing it, and it
    is enough to tell copies of the same document apart.
    """
    target = Path(path)
    try:
        stat = target.stat()
    except OSError:
        return str(target)
    try:
        with open(target, "rb") as handle:
            head = handle.read(65536)
        digest = hashlib.sha256(head).hexdigest()[:16]
    except OSError:
        digest = "nohead"
    return f"{digest}|{stat.st_size}"


def extract_pages(
    path: str | Path,
    max_pages: int = MAX_PAGES,
    *,
    time_budget: float = TIME_BUDGET_SECONDS,
) -> dict[str, Any]:
    """Extract the text of the first ``max_pages`` pages.

    Returns ``{"pages": int|None, "texts": {page_index: text}, "limit": int,
    "error": str|None, "truncated": bool}``.  ``texts`` keys are 0-based page
    indexes.  ``truncated`` is True when the time budget stopped the scan
    before all requested pages were parsed.
    """
    limit = max(1, min(int(max_pages), MAX_PAGES))
    identity = _identity(path)
    cached = _CACHE.get(identity)
    if cached and cached["limit"] >= limit:
        return {
            "pages": cached["pages"],
            "texts": {index: text for index, text in cached["texts"].items() if index < limit},
            "limit": cached["limit"],
            "error": cached["error"],
            "truncated": cached.get("truncated", False),
        }

    try:
        from pypdf import PdfReader  # type: ignore
    except Exception:
        return {"pages": None, "texts": {}, "limit": limit, "error": "未安装 pypdf", "truncated": False}

    error: str | None = None
    page_count: int | None = None
    texts: dict[int, str] = {}
    truncated = False
    started = time.monotonic()
    try:
        reader = PdfReader(str(path))
        page_count = len(reader.pages)
        for index, page in enumerate(reader.pages[:limit]):
            if time.monotonic() - started > time_budget:
                truncated = True
                break
            try:
                texts[index] = page.extract_text() or ""
            except Exception:
                texts[index] = ""
    except Exception as exc:
        error = type(exc).__name__

    _CACHE[identity] = {
        "pages": page_count,
        "texts": texts,
        "limit": limit,
        "error": error,
        "truncated": truncated,
    }
    return {"pages": page_count, "texts": texts, "limit": limit, "error": error, "truncated": truncated}


def sample_text(path: str | Path, max_pages: int = RULE_PAGES) -> dict[str, Any]:
    """Concatenated text of the first ``max_pages`` pages."""
    extracted = extract_pages(path, max_pages)
    texts = extracted["texts"]
    joined = "\n".join(texts[index] for index in sorted(texts))
    return {
        "text": joined,
        "pages": extracted["pages"],
        "error": extracted["error"],
        "parsed": len(texts),
    }


def clear_cache() -> None:
    _CACHE.clear()
