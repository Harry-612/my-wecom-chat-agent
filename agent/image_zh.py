"""图片内是否含中文字符的检测（整理资料注意事项 26.10.26：产品图不能含中文）。

为什么单独一个模块：
- 文件名含中文 ≠ 图内含中文。供应商常发带中文标注/水印的图，文件名却是英文。
- 检测必须走视觉模型（无本地 OCR），所以要做三件事控制成本：
  1. 只测**产品图候选**（1:1、>1000px、jpg），不测所有附件；
  2. 按**图片内容哈希**缓存结果，同一张图只调一次；
  3. 单次运行设上限（默认 20 张），超出的标记「未检测」，不静默放过。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

CACHE_FILE = "image_zh_cache.json"
VISION_MODEL = "hy-vision-2.0-instruct"
PROMPT = "这张图片里是否出现了中文字符（汉字）？只回答一个词：有 或 无。"
MAX_PER_RUN = 20


def _file_hash(path: str | Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()[:32]
    except OSError:
        return ""


def _load_cache(reports_dir: Path) -> dict[str, dict[str, Any]]:
    path = reports_dir / CACHE_FILE
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(reports_dir: Path, cache: dict[str, dict[str, Any]]) -> None:
    try:
        (reports_dir / CACHE_FILE).write_text(
            json.dumps(cache, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:
        pass


def detect_chinese(path: str | Path, client: Any) -> bool | None:
    """单个文件：True=图内有中文 / False=无 / None=检测失败或未检测。"""
    from .vision import image_data_uri

    if client is None:
        return None
    try:
        uri = image_data_uri(path, max_side=768, quality=70)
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
                            {"type": "image_url", "image_url": {"url": uri}},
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
    if "有" in text:
        return True
    if "无" in text:
        return False
    return None


def detect_batch(
    paths: list[str | Path],
    client: Any,
    reports_dir: Path,
    *,
    limit: int = MAX_PER_RUN,
    cache_only: bool = False,
) -> dict[str, bool | None]:
    """批量检测（带内容哈希缓存 + 单轮上限）。返回 {路径: True/False/None}。

    cache_only=True 时只读缓存、绝不调模型——页面接口必须用这个模式，
    否则首次打开一个批次要等十几秒（6 张图 × 模型往返）。检测由后台跑。
    """
    cache = _load_cache(reports_dir)
    out: dict[str, bool | None] = {}
    called = 0
    changed = False
    for raw in paths:
        path = str(raw or "")
        if not path:
            continue
        digest = _file_hash(path)
        if not digest:
            out[path] = None
            continue
        hit = cache.get(digest)
        if isinstance(hit, dict) and "zh" in hit:
            out[path] = bool(hit["zh"])
            continue
        if cache_only:
            out[path] = None          # 只读缓存：没测过的先空着，后台会补
            continue
        if called >= limit:
            out[path] = None          # 超出本轮上限：标记未检测，不假装通过
            continue
        result = detect_chinese(path, client)
        called += 1
        cache[digest] = {"zh": bool(result) if result is not None else None,
                         "checked_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        changed = True
        out[path] = result
    if changed:
        _save_cache(reports_dir, cache)
    return out
