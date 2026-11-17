from __future__ import annotations

"""SKU naming and folder rules.

Rules implemented here are the ones supplied by the business on 2026-10-20:

* Images: ``SKU-1.jpg``, ``SKU-2.jpg`` ...
* First image must be a front/side white-background image.
* Second image should be a scene image, otherwise another white-background angle.
* Last image must be a dimension drawing.
* PDFs: ``SKU-manual.pdf``, ``SKU-ETL.pdf`` ...
* Videos: ``SKU-video.mp4``.
* Chinese pages in a manual are removed from the delivered copy; the original
  file stays in the archive and is never overwritten.
* A supplier folder contains only SKU folders; every file for a SKU lives in
  that SKU folder.  Date/main-image/parameter/report buckets are not allowed.
"""

import os
import re
import shutil
from pathlib import Path
from typing import Any, Iterable

CN_RE = re.compile(r"[\u4e00-\u9fff]")
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".m4v"}
PDF_EXTS = {".pdf"}
EXCEL_EXTS = {".xlsx", ".xls", ".xlsm", ".csv"}
ARCHIVE_EXTS = {".zip", ".rar", ".7z"}
BUCKET_KEYWORDS = ("主图", "说明书", "参数", "报告", "MSDS", "新品", "资料", "图片", "证书", "包装", "检测", "认证", "报价", "价格", "库存")
DATE_RE = re.compile(r"^(?:\d{2,4}[.\-年]\d{1,2}(?:[.\-月]\d{1,2})?|\d{1,2}[.\-]\d{1,2})")
CERT_WORDS = ("ETL", "UL", "CE", "NSF", "ROHS", "FCC", "MSDS", "TESTREPORT", "EXTRACTION", "质检", "检测", "认证", "证书")
ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def sanitize_sku(value: object) -> str:
    raw = ILLEGAL.sub("-", str(value or "").strip())
    raw = re.sub(r"\s+", "-", raw).strip(".-_")
    return raw or "UNKNOWN"


def sanitize_function(value: object, fallback: str = "doc") -> str:
    raw = str(value or "").strip().lower()
    raw = ILLEGAL.sub("-", raw)
    raw = re.sub(r"[\s_]+", "-", raw)
    raw = re.sub(r"[^a-z0-9\-]+", "", raw)
    raw = re.sub(r"-{2,}", "-", raw).strip("-")
    return raw[:32] or fallback


def _ext(path: str | Path) -> str:
    suffix = Path(path).suffix.lower()
    if suffix == ".jpeg":
        return ".jpg"
    return suffix or ".bin"


def _area(item: dict[str, Any]) -> int:
    try:
        return int(item.get("width") or 0) * int(item.get("height") or 0)
    except (TypeError, ValueError):
        return 0


def _ratio(item: dict[str, Any]) -> float:
    try:
        width = float(item.get("width") or 0)
        height = float(item.get("height") or 0)
        return width / height if height else 0.0
    except (TypeError, ValueError):
        return 0.0


def infer_sku_from_name(name: str) -> str:
    """Infer a SKU from a file/folder name such as ``ABC123-1.jpg``.

    This is for folder cleanup, not for final naming.  It removes common
    suffixes (sequence numbers, Chinese labels, parentheses) and accepts a
    token that contains both letters and digits.
    """
    stem = Path(str(name or "")).stem
    stem = re.sub(r"[（(][^）)]*[）)]", " ", stem)
    stem = re.sub(r"[\u4e00-\u9fff]+", " ", stem)
    stem = re.sub(r"[-_]\d{1,3}$", "", stem)
    stem = re.sub(r"(?<=[A-Za-z])\d{4}$", "", stem)
    for token in re.split(r"[\s_]+", stem.strip()):
        token = token.strip(".-_")
        if len(token) < 3:
            continue
        if not re.fullmatch(r"[A-Za-z0-9.-]+", token):
            continue
        if re.search(r"[A-Za-z]", token) and re.search(r"\d", token):
            return token
    return ""


def classify_image(item: dict[str, Any]) -> str:
    name = str(item.get("file_name") or "").lower()
    ratio = _ratio(item)
    width = int(item.get("width") or 0)
    height = int(item.get("height") or 0)
    min_side = min(width, height)
    if min_side and min_side < 200:
        # Member8950a images are usually icons/emoji/screenshots, not product shots.
        return "other"
    if any(word in name for word in ("尺寸", "dimension", "size")):
        return "dimension"
    if item.get("white_background") and min_side >= 250 and (ratio >= 2.0 or 0 < ratio <= 0.5):
        return "dimension"
    if item.get("white_background"):
        return "white"
    if 0.7 <= ratio <= 1.5 and min_side >= 800:
        return "scene"
    return "other"


def _front_image(images: list[dict[str, Any]]) -> dict[str, Any] | None:
    whites = [item for item in images if classify_image(item) == "white"]
    if not whites:
        return None
    preferred = [
        item for item in whites
        if any(word in str(item.get("file_name") or "").lower() for word in ("主图", "正面", "正侧", "front", "main"))
    ]
    pool = preferred or whites
    return max(pool, key=_area)


def plan_images(sku: str, images: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    issues: list[str] = []
    if not images:
        return [], ["未发现供应商图片"]
    decorated = []
    for item in images:
        decorated.append({**item, "_role": classify_image(item)})
    front = _front_image(decorated)
    dimensions = [item for item in decorated if item["_role"] == "dimension"]
    whites = [item for item in decorated if item["_role"] == "white" and item is not front]
    scenes = [item for item in decorated if item["_role"] == "scene"]
    others = [item for item in decorated if item["_role"] == "other"]
    if not front:
        issues.append("未识别到正侧面白底图，SKU-1 的首图角色需人工确认")
    if not dimensions:
        issues.append("未识别到尺寸图，最后一张图的角色需人工确认")
    if len(decorated) == 1:
        issues.append("仅 1 张图片，无法同时满足首图白底与末图尺寸图")
    ordered: list[dict[str, Any]] = []
    if front:
        ordered.append(front)
    whites = sorted(whites, key=_area, reverse=True)
    scenes = sorted(scenes, key=_area, reverse=True)
    others = sorted(others, key=_area, reverse=True)
    # Rule: image 2 is a scene image when available; otherwise another
    # white-background angle.
    if scenes:
        ordered.append(scenes.pop(0))
    elif whites:
        ordered.append(whites.pop(0))
    ordered.extend(whites)
    ordered.extend(scenes)
    ordered.extend(others)
    # A dimension image must be last.  If several exist, keep the largest last
    # and put the rest just before it.
    if dimensions:
        dimensions = sorted(dimensions, key=_area, reverse=True)
        ordered.extend(dimensions[:-1])
        ordered.append(dimensions[-1])
    result = []
    for index, item in enumerate(ordered, start=1):
        source = str(item.get("file_path") or "")
        ext = _ext(source or item.get("file_name") or "")
        role = item["_role"]
        if index == 1 and front:
            role = "white_front"
        elif index == len(ordered) and dimensions:
            role = "dimension"
        # 网盘标准格式（参照同事归档）：图片「SKU (1).jpg」，空格+括号序号
        # 用户 2026-11-12 确认的命名规范：sku-数字（连字符，不是括号）
        target_name = f"{sanitize_sku(sku)}-{index}{ext}"
        item_issues = []
        if ext not in {".jpg"}:
            item_issues.append(f"图片格式为 {ext}，SOP 优先 JPG")
        if item.get("width") and item.get("height") and (int(item["width"]) <= 1000 or int(item["height"]) <= 1000):
            item_issues.append(f"像素 {item.get('width')}×{item.get('height')}，低于 1000×1000")
        # 1:1 就是 1:1，没有容差（2026-11-13 用户明确：规则要严苛）
        if item.get("ratio") and float(item["ratio"]) != 1.0:
            item_issues.append(f"宽高比 {item.get('ratio')}，不是 1:1")
        if any(word in str(item.get("file_name") or "") for word in ("企业微信截图", "截图", "Screenshot")):
            item_issues.append("文件名显示为截图，需确认是否为供应商原始素材")
        result.append({
            "source": source,
            "original_name": str(item.get("file_name") or Path(source).name),
            "target_name": target_name,
            "category": "image",
            "role": role,
            "order": index,
            "issues": item_issues,
            "width": item.get("width"),
            "height": item.get("height"),
            "ratio": item.get("ratio"),
            "white_background": item.get("white_background"),
        })
    return result, issues


def _cert_type(name: str) -> str:
    upper = name.upper()
    for word in CERT_WORDS:
        if word in upper:
            return word.replace("TESTREPORT", "TEST-REPORT")
    return "CERT"


def _manual_pages(source: str | Path) -> dict[str, Any]:
    from .pdf_text import extract_pages

    extracted = extract_pages(source, max_pages=60)
    if extracted["pages"] is None:
        return {
            "status": "error",
            "chinese_pages": [],
            "page_count": None,
            "reason": extracted["error"] or "无法打开 PDF",
        }
    texts = extracted["texts"]
    chinese_pages: list[int] = []
    text_pages = 0
    for index in sorted(texts):
        content = texts[index]
        if content.strip():
            text_pages += 1
        if CN_RE.search(content):
            chinese_pages.append(index + 1)
    if extracted.get("truncated"):
        # The scan ran out of time budget, so the remaining pages are unknown.
        # Reporting "no Chinese" here would be a false clean bill of health.
        if chinese_pages:
            return {
                "status": "chinese_pages",
                "chinese_pages": chinese_pages,
                "page_count": extracted["pages"],
                "reason": "",
            }
        return {
            "status": "unverifiable",
            "chinese_pages": [],
            "page_count": extracted["pages"],
            "reason": "解析超时，仅扫描了前 %d 页" % len(texts),
        }
    if text_pages == 0:
        return {"status": "unverifiable", "chinese_pages": [], "page_count": extracted["pages"], "reason": "无文本层，可能是扫描版"}
    if chinese_pages:
        return {"status": "chinese_pages", "chinese_pages": chinese_pages, "page_count": extracted["pages"], "reason": ""}
    return {"status": "no_chinese", "chinese_pages": [], "page_count": extracted["pages"], "reason": ""}


def clean_manual(source: str | Path, sku: str, staging_dir: str | Path) -> dict[str, Any]:
    """Create a delivered manual without Chinese pages.  Never modifies source."""
    info = _manual_pages(source)
    result = {
        "source": str(source),
        "delivered_source": str(source),
        "target_name": f"{sanitize_sku(sku)}-manual.pdf",
        "status": info["status"],
        "chinese_pages": info["chinese_pages"],
        "page_count": info["page_count"],
        "issues": [],
    }
    if info["status"] == "no_chinese":
        return result
    if info["status"] == "unverifiable":
        result["issues"].append(f"说明书中文页无法自动检测（{info['reason']}），需人工核对")
        return result
    if info["status"] == "error":
        result["issues"].append(f"说明书解析失败（{info['reason']}），需人工核对")
        return result
    if info["status"] == "chinese_pages":
        chinese = set(info["chinese_pages"])
        if len(chinese) >= (info["page_count"] or 0):
            result["issues"].append(f"说明书 {info['page_count']} 页全部为中文，无法生成交付副本")
            result["status"] = "all_chinese"
            return result
        try:
            from pypdf import PdfReader, PdfWriter  # type: ignore
            reader = PdfReader(str(source))
            writer = PdfWriter()
            for index, page in enumerate(reader.pages, start=1):
                if index not in chinese:
                    writer.add_page(page)
            target_dir = Path(staging_dir) / sanitize_sku(sku)
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / result["target_name"]
            with target.open("wb") as handle:
                writer.write(handle)
            result["delivered_source"] = str(target)
            result["status"] = "cleaned"
            result["issues"].append(
                f"说明书检测到中文页 {','.join(str(page) for page in sorted(chinese))}，"
                f"已生成去除中文页的交付副本（共 {info['page_count']} 页，交付 {info['page_count'] - len(chinese)} 页；原始文件保留）"
            )
        except Exception as exc:
            result["status"] = "error"
            result["issues"].append(f"生成去中文页副本失败（{type(exc).__name__}），需人工处理")
    return result


def plan_documents(sku: str, files: list[dict[str, Any]], staging_dir: str | Path) -> tuple[list[dict[str, Any]], list[str]]:
    issues: list[str] = []
    manuals = []
    certs = []
    others = []
    for item in files:
        name = str(item.get("file_name") or Path(str(item.get("file_path") or "")).name)
        lower = name.lower()
        category = str(item.get("category") or "")
        if category == "manual" or any(word.lower() in lower for word in ("说明书", "manual", "instruction", "安装指南")):
            manuals.append(item)
        elif category == "certification" or any(word.lower() in lower for word in CERT_WORDS):
            certs.append(item)
        else:
            others.append(item)
    result: list[dict[str, Any]] = []
    used: dict[str, int] = {}

    def unique(base: str) -> str:
        used[base] = used.get(base, 0) + 1
        return base if used[base] == 1 else f"{Path(base).stem}-{used[base]}{Path(base).suffix}"

    for item in manuals:
        source = str(item.get("file_path") or "")
        cleaned = clean_manual(source, sku, staging_dir)
        issues.extend(cleaned["issues"])
        name = unique(f"{sanitize_sku(sku)} 说明书.pdf")
        result.append({
            "source": cleaned["delivered_source"],
            "original_source": source,
            "original_name": str(item.get("file_name") or Path(source).name),
            "target_name": name,
            "category": "manual",
            "role": "manual",
            "order": 0,
            "issues": cleaned["issues"],
            "manual_status": cleaned["status"],
            "chinese_pages": cleaned["chinese_pages"],
        })
    for item in certs:
        source = str(item.get("file_path") or "")
        name = str(item.get("file_name") or Path(source).name)
        cert = _cert_type(name)
        target = unique(f"{sanitize_sku(sku)} {cert}.pdf")
        result.append({
            "source": source,
            "original_name": name,
            "target_name": target,
            "category": "certification",
            "role": cert.lower(),
            "order": 0,
            "issues": [] if sanitize_sku(sku).lower() in name.lower() else [f"认证文件名未包含 SKU，已按规则重命名为 {target}"],
        })
    for item in others:
        source = str(item.get("file_path") or "")
        name = str(item.get("file_name") or Path(source).name)
        lower = name.lower()
        ext = _ext(source or name)
        if any(word in lower for word in ("参数", "规格", "spec")):
            function = "spec"
        elif any(word in lower for word in ("报价", "价格", "price")):
            function = "price"
        elif any(word in lower for word in ("库存", "stock")):
            function = "stock"
        elif ext in ARCHIVE_EXTS:
            function = "assets"
        else:
            function = "doc"
        target = unique(f"{sanitize_sku(sku)}-{function}{ext}")
        result.append({
            "source": source,
            "original_name": name,
            "target_name": target,
            "category": "document",
            "role": function,
            "order": 0,
            "issues": [],
        })
    return result, issues


def plan_videos(sku: str, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for index, item in enumerate(files, start=1):
        source = str(item.get("file_path") or "")
        ext = _ext(source or item.get("file_name") or "")
        target = f"{sanitize_sku(sku)}-video{ext}" if index == 1 else f"{sanitize_sku(sku)}-video-{index}{ext}"
        result.append({
            "source": source,
            "original_name": str(item.get("file_name") or Path(source).name),
            "target_name": target,
            "category": "video",
            "role": "video",
            "order": index,
            "issues": [],
        })
    return result


def plan_sku_files(sku_record: dict[str, Any], staging_dir: str | Path) -> dict[str, Any]:
    sku = str(sku_record.get("sku") or "")
    media = [
        item for item in sku_record.get("media") or []
        if str(item.get("sender_role") or "") == "supplier" and str(item.get("category") or "") != "payment"
    ]
    all_images = [item for item in media if str(item.get("category") or "") == "image"]
    images = []
    tiny_images = []
    for item in all_images:
        try:
            min_side = min(int(item.get("width") or 0), int(item.get("height") or 0))
        except (TypeError, ValueError):
            min_side = 0
        if min_side and min_side < 200:
            tiny_images.append(item)
        else:
            images.append(item)
    videos = [item for item in media if str(item.get("category") or "") == "video"]
    documents = [item for item in media if str(item.get("category") or "") not in {"image", "video"}]
    image_plan, image_issues = plan_images(sku, images)
    image_issues.extend(
        f"图片 {item.get('file_name') or Path(str(item.get('file_path') or '')).name} 尺寸过小（{item.get('width')}×{item.get('height')}），未纳入产品图命名"
        for item in tiny_images
    )
    document_plan, document_issues = plan_documents(sku, documents, staging_dir)
    video_plan = plan_videos(sku, videos)
    files = image_plan + document_plan + video_plan
    issues = image_issues + document_issues
    shared_sources = {
        str(item.get("file_path") or "")
        for item in media
        if item.get("shared_across_skus")
    }
    file_sources = {
        source
        for item in files
        for source in (str(item.get("source") or ""), str(item.get("original_source") or ""))
        if source
    }
    shared_sources &= file_sources
    if shared_sources:
        issues.append(
            f"{len(shared_sources)} 个附件同时关联多个 SKU，已复制到每个 SKU 文件夹；需确认是否应拆分到单一 SKU"
        )
        for item in files:
            if str(item.get("source") or "") in shared_sources or str(item.get("original_source") or "") in shared_sources:
                item["issues"].append("同一附件同时关联多个 SKU，需确认归属")
    # Duplicate target names across categories are impossible by prefix, but
    # guard anyway for unusual extensions.
    seen: dict[str, int] = {}
    for item in files:
        name = item["target_name"]
        if name in seen:
            seen[name] += 1
            stem = Path(name).stem
            ext = Path(name).suffix
            item["target_name"] = f"{stem}-{seen[name]}{ext}"
            item["issues"].append(f"目标文件名重复，已追加序号：{item['target_name']}")
        else:
            seen[name] = 1
    return {
        "sku": sku,
        "folder_name": sanitize_sku(sku),
        "files": files,
        "issues": issues,
        "image_count": len(image_plan),
        "document_count": len(document_plan),
        "video_count": len(video_plan),
        "first_image_role": image_plan[0]["role"] if image_plan else "",
        "last_image_role": image_plan[-1]["role"] if image_plan else "",
        "has_front_white": any(item["role"] == "white_front" for item in image_plan),
        "has_dimension_last": bool(image_plan) and image_plan[-1]["role"] == "dimension",
    }


# ---------------------------------------------------------------------------
# Folder audit
# ---------------------------------------------------------------------------


def _entry_kind(name: str, is_dir: bool) -> str:
    lower = name.lower()
    if is_dir:
        if any(keyword.lower() in lower for keyword in BUCKET_KEYWORDS) or DATE_RE.match(name):
            return "bad_folder"
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{2,}", name):
            return "sku_folder"
        return "unknown_folder"
    if re.search(r"\.[A-Za-z0-9]{2,5}$", name):
        return "file"
    return "unknown"


def scan_supplier_folder(root: str, category: str, supplier_code: str) -> dict[str, Any]:
    # AI 整理后的成品目录：\AI\AI整理\类目\供应商（2026-11-13 从「供应商图片」挪过来）
    path = Path(root) / "AI" / "AI整理" / (category or "未分类") / (supplier_code or "UNKNOWN")
    result: dict[str, Any] = {
        "path": str(path),
        "accessible": False,
        "entries": [],
        "counts": {},
        "issues": [],
        "error": None,
    }
    try:
        from .netdisk_auth import ensure_connection
        ensure_connection()
    except Exception:
        pass
    try:
        if not path.exists():
            result["error"] = "目录不存在或未映射"
            return result
        entries = list(os.scandir(path))
    except PermissionError:
        result["error"] = "Permission denied：网盘权限未开通或当前账号无访问权"
        return result
    except OSError as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    result["accessible"] = True
    counts: dict[str, int] = {}
    for entry in sorted(entries, key=lambda item: item.name):
        kind = _entry_kind(entry.name, entry.is_dir())
        item = {"name": entry.name, "kind": kind, "is_dir": entry.is_dir()}
        if entry.is_dir():
            try:
                nested = [child.name for child in os.scandir(entry.path) if child.is_dir()]
            except OSError:
                nested = []
            if nested:
                item["nested_folders"] = nested
                result["issues"].append(f"{entry.name} 内还有子文件夹：{', '.join(nested[:6])}；同 SKU 文件必须平铺")
        if kind == "bad_folder":
            result["issues"].append(f"{entry.name} 是日期/主图/参数/报告类中间文件夹，应拆分到 SKU 文件夹")
        elif kind == "unknown_folder":
            result["issues"].append(f"{entry.name} 不是 SKU 文件夹，需确认归属")
        elif kind == "file":
            from .sop_extract import extract_skus
            skus = extract_skus(entry.name)
            if not skus:
                inferred = infer_sku_from_name(entry.name)
                skus = [inferred] if inferred else []
            if skus:
                item["inferred_skus"] = skus
                result["issues"].append(f"{entry.name} 是散落文件，应移入 {skus[0]} 文件夹")
            else:
                result["issues"].append(f"{entry.name} 是散落文件且文件名无 SKU，需人工归属")
        counts[kind] = counts.get(kind, 0) + 1
        result["entries"].append(item)
    result["counts"] = counts
    return result


def _cleanup_target_name(sku: str, ext: str, counters: dict[str, int]) -> str:
    key = f"{sku}:{ext}"
    counters[key] = counters.get(key, 0) + 1
    index = counters[key]
    sku_part = sanitize_sku(sku)
    if ext in IMAGE_EXTS:
        return f"{sku_part}-{index}{ext}"
    if ext in VIDEO_EXTS:
        return f"{sku_part}-video{ext}" if index == 1 else f"{sku_part}-video-{index}{ext}"
    if ext in PDF_EXTS:
        return f"{sku_part}-doc.pdf" if index == 1 else f"{sku_part}-doc-{index}.pdf"
    return f"{sku_part}-doc{ext}" if index == 1 else f"{sku_part}-doc-{index}{ext}"


def plan_folder_normalization(root: str, category: str, supplier_code: str) -> dict[str, Any]:
    audit = scan_supplier_folder(root, category, supplier_code)
    plan: list[dict[str, Any]] = []
    counters: dict[str, int] = {}
    if not audit["accessible"]:
        return {"audit": audit, "moves": [], "gates": [audit["error"]]}
    base = Path(audit["path"])
    for entry in audit["entries"]:
        path = base / entry["name"]
        if entry["kind"] == "bad_folder" or (entry["kind"] == "sku_folder" and entry.get("nested_folders")):
            for file in sorted(path.rglob("*")):
                if not file.is_file():
                    continue
                from .sop_extract import extract_skus
                skus = extract_skus(file.name) or extract_skus(file.parent.name)
                if not skus:
                    inferred = infer_sku_from_name(file.name)
                    skus = [inferred] if inferred else []
                if not skus:
                    plan.append({
                        "source": str(file),
                        "sku": "",
                        "target_name": "",
                        "reason": f"{entry['name']} 内文件无法从文件名/父目录识别 SKU",
                        "status": "gate",
                    })
                    continue
                sku = skus[0]
                ext = _ext(file)
                target_name = _cleanup_target_name(sku, ext, counters)
                plan.append({
                    "source": str(file),
                    "sku": sku,
                    "target_name": target_name,
                    "reason": f"从 {entry['name']} 拆分到 SKU 文件夹（序号/功能名需在正式命名时重排）",
                    "status": "planned",
                })
        elif entry["kind"] == "file" and entry.get("inferred_skus"):
            file = path
            sku = entry["inferred_skus"][0]
            plan.append({
                "source": str(file),
                "sku": sku,
                "target_name": _cleanup_target_name(sku, _ext(file), counters),
                "reason": "散落文件移入 SKU 文件夹",
                "status": "planned",
            })
    return {"audit": audit, "moves": plan, "gates": [item["reason"] for item in plan if item["status"] == "gate"]}
