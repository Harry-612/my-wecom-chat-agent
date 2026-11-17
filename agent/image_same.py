"""跨源图片同款比对（整理资料注意事项 26.10.26：每张图都要是对应 SKU、同一款）。

同一 SKU 的图片可能来自三个地方：供应商群直接发的图、Excel 内嵌图、压缩包里的图。
肉眼看不出来混进来的别款，靠视觉模型两两比对：

- 以「第一张图」为基准（通常是主图），逐张比；
- 返回不一致的图片清单，供人工复核；
- 结果按「两张图的内容哈希 + 顺序无关」缓存，同一对只比一次；
- 每轮上限 6 次比对，超出的标「未比对」。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

CACHE_FILE = "image_same_cache.json"
VISION_MODEL = "hy-vision-2.0-instruct"
PROMPT = "这两张图片是同一款产品吗（看外观、颜色、结构、细节）？只回答一个词：是 或 否。"
MAX_COMPARE = 6


def _hash(path: str | Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()[:24]
    except OSError:
        return ""


def _load(reports_dir: Path) -> dict[str, Any]:
    try:
        return json.loads((reports_dir / CACHE_FILE).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(reports_dir: Path, cache: dict[str, Any]) -> None:
    try:
        (reports_dir / CACHE_FILE).write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def compare_pair(a: str | Path, b: str | Path, client: Any) -> bool | None:
    """两张图是否同一款：True 同款 / False 不同款 / None 判断不了。"""
    from .vision import image_data_uri

    if client is None:
        return None
    try:
        ua = image_data_uri(a, max_side=640, quality=65)
        ub = image_data_uri(b, max_side=640, quality=65)
    except Exception:
        return None
    try:
        resp = client._request(
            "/chat/completions",
            payload={
                "model": VISION_MODEL,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": PROMPT},
                            {"type": "image_url", "image_url": {"url": ua}},
                            {"type": "image_url", "image_url": {"url": ub}},
                        ],
                    }
                ],
                "max_tokens": 8,
            },
            method="POST",
        )
    except Exception:
        return None
    try:
        text = str(resp["choices"][0]["message"]["content"] or "").strip()
    except Exception:
        return None
    if "是" in text:
        return True
    if "否" in text:
        return False
    return None


def check_same_sku(
    paths: list[str | Path],
    client: Any,
    reports_dir: Path,
    *,
    limit: int = MAX_COMPARE,
    cache_only: bool = False,
) -> dict[str, Any]:
    """以第一张为基准，找出疑似不同款的图。

    返回 {"base": 基准图, "mismatch": [疑似不同款], "compared": 比对次数, "skipped": 未比对张数}
    """
    valid = [str(p) for p in paths if p]
    if len(valid) < 2:
        return {"base": valid[0] if valid else "", "mismatch": [], "compared": 0, "skipped": 0}
    cache = _load(reports_dir)
    base = valid[0]
    base_h = _hash(base)
    mismatch: list[str] = []
    compared = 0
    skipped = 0
    changed = False
    for other in valid[1:]:
        other_h = _hash(other)
        if not base_h or not other_h:
            skipped += 1
            continue
        key = "|".join(sorted([base_h, other_h]))
        if key in cache:
            if cache[key].get("same") is False:
                mismatch.append(other)
            compared += 1
            continue
        if cache_only:
            skipped += 1
            continue
        if compared >= limit:
            skipped += 1
            continue
        same = compare_pair(base, other, client)
        compared += 1
        cache[key] = {"same": same, "checked_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        changed = True
        if same is False:
            mismatch.append(other)
    if changed:
        _save(reports_dir, cache)
    return {"base": base, "mismatch": mismatch, "compared": compared, "skipped": skipped}
