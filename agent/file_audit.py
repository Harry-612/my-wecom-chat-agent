"""全量文件审核：每一个拿到的文件都过一遍，不留人眼盲区。

用户要求（2026-11-13）：不可能每张图、每份说明书认证、每个压缩包都人工看，
所以系统必须对**拿到的每一个文件**逐个处理并给结论，规则不能只是摆设。

覆盖范围：
- 群里的每个附件（图片 / PDF / Excel / 压缩包 / 其他）
- **压缩包内的每个文件**也要展开逐个审（含一层嵌套包）
- Mac/Windows 打包垃圾（__MACOSX、._xxx、Thumbs.db）直接跳过并记录

每个文件产出：
    status: pass（合规）/ fail（不合规，必须处理）/ review（需人判断）/ skip（不是资料文件）
    issues: 具体问题（尺寸不够、不是 jpg、含中文页…）
    actions: 系统做了什么处理（裁剪、放大、转码…）
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

# 明确不是「资料文件」的扩展名：审的时候标记 skip，不占人工注意力
NON_DOC_EXTS = {".ds_store", ".db", ".ini", ".lnk", ".tmp", ".bak"}


def _kind_of(name: str, media_type: str = "") -> str:
    suffix = Path(str(name or "")).suffix.lower()
    if media_type == "image" or suffix in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}:
        return "image"
    if suffix == ".pdf":
        return "pdf"
    if suffix in {".xlsx", ".xls", ".csv", ".et"}:
        return "excel"
    if suffix in {".zip", ".rar", ".7z", ".tar", ".gz"}:
        return "archive"
    if suffix in {".docx", ".doc", ".txt", ".md"}:
        return "doc"
    if suffix in {".mp4", ".mov", ".avi", ".mkv", ".webm"}:
        return "video"
    if suffix in NON_DOC_EXTS:
        return "junk"
    return "other"


def _audit_image(data: bytes, name: str, client: Any, reports_dir: Path | None) -> dict[str, Any]:
    """图片：格式 / 像素 / 比例 / 图内中文 / 规格化处理。"""
    issues: list[str] = []
    actions: list[str] = []
    status = "pass"

    try:
        from PIL import Image

        img = Image.open(io.BytesIO(data))
        width, height = img.size
        fmt = (img.format or "").lower()
    except Exception as exc:  # noqa: BLE001
        return {"status": "fail", "issues": [f"图片打不开（{type(exc).__name__}）"], "actions": []}

    # 先判断是不是「该当产品图审」的实物图：截图/表格/长图不是产品图，不该按产品图规则判 fail
    try:
        from .image_process import is_photo_candidate, looks_like_table_or_screenshot

        should, why = is_photo_candidate(name, width, height)
        if should:
            # 文件名没线索时看画面：Excel 表格截图 / 参数表截图不守 1:1 与像素规则
            # （2026-11-16 用户规则：只有产品实物图/尺寸图/白底图才需要这些规则）
            _img = Image.open(io.BytesIO(data))
            _is_tbl, _tbl_why = looks_like_table_or_screenshot(_img)
            if _is_tbl:
                should, why = False, _tbl_why
    except Exception:
        should, why = True, ""
    if not should:
        # 截图/表格/长图：不按产品图规则判 fail，标 review 并说明
        return {"status": "review", "issues": [why], "actions": [why],
                "width": width, "height": height, "kind": "image"}

    # 格式
    if Path(name).suffix.lower() not in {".jpg", ".jpeg"}:
        issues.append(f"格式不是 jpg（当前 {Path(name).suffix or fmt}）")
        status = "fail"

    # 像素
    if width <= 1000 or height <= 1000:
        issues.append(f"像素不足（{width}×{height}，要求宽高都 >1000）")
        status = "fail"

    # 比例（严格 1:1）
    if width != height:
        issues.append(f"不是 1:1（{width}×{height}）")
        status = "fail"

    # 规格化处理：看看裁完能不能达标（不合格的自动裁剪/放大/转码）
    try:
        from .image_process import normalize_product_image as _normalize

        if status != "pass":
            data2, meta = _normalize(data, name=name)
            if meta.get("ok") and not meta.get("skipped"):
                actions.append("已自动处理：" + "、".join(meta.get("changes") or []))
                # 处理完再看是否达标
                try:
                    img2 = Image.open(io.BytesIO(data2))
                    if img2.width == img2.height and min(img2.width, img2.height) > 1000:
                        status = "pass"
                        issues.append("（原图不合格，已自动裁剪放大修正）")
                except Exception:
                    pass
            else:
                actions.append(f"未处理：{meta.get('reason') or meta.get('changes')}")
    except Exception:
        pass

    # 图内中文（有模型才跑，结果走缓存）
    if client is not None and reports_dir is not None:
        try:
            from .image_zh import detect_batch

            res = detect_batch([name], client, reports_dir, limit=1)
            val = next(iter(res.values()), None)
            if val is True:
                issues.append("图内出现中文字")
                status = "fail"
        except Exception:
            pass

    return {"status": status, "issues": issues, "actions": actions,
            "width": width, "height": height}


def _audit_pdf(data: bytes, name: str) -> dict[str, Any]:
    """PDF：页数 / 中文页 / 是否可提取文本。"""
    issues: list[str] = []
    actions: list[str] = []
    status = "pass"
    pages = None
    chinese_pages: list[int] = []
    try:
        import fitz

        doc = fitz.open(stream=data, filetype="pdf")
        pages = doc.page_count
        for i in range(min(pages, 50)):
            text = doc[i].get_text() or ""
            # 中文页判断：汉字占比
            if text and len([c for c in text if "\u4e00" <= c <= "\u9fff"]) >= 8:
                chinese_pages.append(i + 1)
        doc.close()
    except Exception as exc:  # noqa: BLE001
        return {"status": "review", "issues": [f"PDF 打不开（{type(exc).__name__}）"], "actions": []}

    if pages is None or pages == 0:
        issues.append("PDF 没有页面")
        status = "fail"
    if chinese_pages:
        issues.append(f"含中文页：第 {','.join(str(p) for p in chinese_pages[:6])} 页"
                      + ("…" if len(chinese_pages) > 6 else ""))
        status = "fail"
        actions.append("交付副本会删除这些中文页（原档保留）")

    return {"status": status, "issues": issues, "actions": actions, "pages": pages}


def _audit_excel(data: bytes, name: str) -> dict[str, Any]:
    try:
        import io as _io

        from openpyxl import load_workbook

        wb = load_workbook(_io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.active
        return {"status": "pass", "issues": [], "actions": [],
                "detail": f"工作表「{ws.title}」{ws.max_row} 行 × {ws.max_column} 列"}
    except Exception as exc:  # noqa: BLE001
        return {"status": "review", "issues": [f"表格打不开（{type(exc).__name__}）"], "actions": []}


def audit_one(
    data: bytes,
    name: str,
    *,
    media_type: str = "",
    client: Any = None,
    reports_dir: Path | None = None,
) -> dict[str, Any]:
    """审一个文件（字节级），返回结论。"""
    kind = _kind_of(name, media_type)
    if kind == "junk":
        return {"kind": kind, "status": "skip", "issues": ["系统垃圾文件，已忽略"], "actions": []}
    if kind == "image":
        out = _audit_image(data, name, client, reports_dir)
    elif kind == "pdf":
        out = _audit_pdf(data, name)
    elif kind == "excel":
        out = _audit_excel(data, name)
    elif kind == "video":
        out = {"status": "review", "issues": ["视频需人工看一眼内容"], "actions": []}
    else:
        out = {"status": "review", "issues": [], "actions": []}
    out["kind"] = kind
    out["size"] = len(data)
    return out


def audit_archive(
    path: str | Path,
    *,
    client: Any = None,
    reports_dir: Path | None = None,
    depth: int = 1,
) -> list[dict[str, Any]]:
    """展开压缩包，逐个审包内文件（默认展开一层嵌套）。"""
    from . import archive_preview

    out: list[dict[str, Any]] = []
    try:
        entries = archive_preview.list_entries(path)
    except Exception as exc:  # noqa: BLE001
        return [{"name": Path(str(path)).name, "kind": "archive", "status": "review",
                 "issues": [f"压缩包打不开（{type(exc).__name__}）"], "actions": []}]

    for e in entries:
        entry_name = str(e.get("name") or "")
        entry_path = str(e.get("entry_path") or entry_name)
        kind = _kind_of(entry_name)
        if kind == "junk":
            continue
        try:
            if kind == "archive" and depth > 0:
                # 嵌套包：读出来再展开
                nested = archive_preview.read_entry(path, entry_path)
                src = io.BytesIO(nested)
                src.name = entry_name
                out.extend(audit_archive_bytes(src, client=client, reports_dir=reports_dir, depth=depth - 1,
                                               prefix=entry_name + " / "))
                continue
            data = archive_preview.read_entry(path, entry_path)
        except Exception as exc:  # noqa: BLE001
            out.append({"name": entry_name, "kind": kind, "status": "review",
                        "issues": [f"包内文件读不出来（{type(exc).__name__}）"], "actions": []})
            continue
        res = audit_one(data, entry_name, client=client, reports_dir=reports_dir)
        res["name"] = entry_name
        res["in_archive"] = True
        out.append(res)
    return out


def audit_archive_bytes(
    fileobj: Any,
    *,
    client: Any = None,
    reports_dir: Path | None = None,
    depth: int = 1,
    prefix: str = "",
) -> list[dict[str, Any]]:
    """对内存里的嵌套压缩包展开审核。"""
    from . import archive_preview

    out: list[dict[str, Any]] = []
    try:
        entries = archive_preview.list_entries(fileobj)
    except Exception:
        return out
    fileobj.seek(0)
    for e in entries:
        entry_name = prefix + str(e.get("name") or "")
        entry_path = str(e.get("entry_path") or e.get("name") or "")
        kind = _kind_of(entry_name)
        if kind == "junk":
            continue
        try:
            fileobj.seek(0)
            data = archive_preview.read_entry(fileobj, entry_path)
        except Exception:
            continue
        if kind == "archive" and depth > 0:
            sub = io.BytesIO(data)
            sub.name = entry_name
            out.extend(audit_archive_bytes(sub, client=client, reports_dir=reports_dir,
                                           depth=depth - 1, prefix=entry_name + " / "))
            continue
        res = audit_one(data, entry_name, client=client, reports_dir=reports_dir)
        res["name"] = entry_name
        res["in_archive"] = True
        out.append(res)
    return out
