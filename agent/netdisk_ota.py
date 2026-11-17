from __future__ import annotations

from .local_paths import state_home

"""Network-disk and Ota-table adapters.

The network disk is permission controlled by the company.  This module never
writes unless the caller explicitly passes ``confirm_write=True`` and the
share is readable.  When access is denied it returns a manifest plus a human
gate instead of failing the whole run.

The Ota table is a Kingsoft (WPS) online sheet.  There is no public write
credential in this project, so the supported workflow is:
export the online sheet to xlsx -> build a draft copy -> human review ->
import back into Kingsoft.  The original export is never modified.
"""

import json
import os
import shutil
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterable

from . import naming
from .netdisk_auth import ensure_connection
from .sop_rules import sha256_file, text

SHANGHAI = timezone(timedelta(hours=8))

OTA_COLUMNS: list[tuple[str, str, int]] = [
    ("supplier_code", "供应商代码", 12),
    ("supplier_name", "供应商", 28),
    ("batch_no", "批次编号", 16),
    ("sku", "SKU", 20),
    ("category", "类目", 12),
    ("region", "国家/区域", 12),
    ("platform", "平台", 14),
    ("owner", "负责人", 10),
    ("priority_level", "优先级", 8),
    ("stock", "库存", 10),
    ("replenishment_plan", "补货计划", 20),
    ("stock_as_of", "库存快照时间", 18),
    ("product_link", "产品链接", 36),
    ("product_color", "产品颜色", 14),
    ("product_dimensions", "产品尺寸", 18),
    ("package_dimensions", "包装尺寸", 18),
    ("net_weight", "净重", 10),
    ("gross_weight", "毛重", 10),
    ("pickup_ddp_price", "自提DDP", 12),
    ("dropship_price", "一件代发", 12),
    ("shipping_method", "物流方式", 24),
    ("packaging_language", "包装语言", 20),
    ("certifications", "认证", 24),
    ("manual_path", "说明书", 30),
    ("image_paths", "图片", 40),
    ("netdisk_path", "网盘目录", 40),
    ("status", "状态", 14),
    ("ota_remark", "奥塔表备注", 30),
    ("evidence", "证据索引", 40),
]

OTA_SYNONYMS = {
    "supplier_code": ("供应商代码", "供应商编码", "supplier code"),
    "supplier_name": ("供应商", "供应商名称", "supplier"),
    "batch_no": ("批次编号", "批次", "batch"),
    "sku": ("sku", "产品型号", "型号", "编码", "货号"),
    "category": ("类目", "分类", "大类目", "category"),
    "region": ("国家", "区域", "region", "country"),
    "platform": ("平台", "platform"),
    "owner": ("负责人", "owner"),
    "priority_level": ("优先级", "等级", "priority"),
    "stock": ("库存", "可售库存", "stock"),
    "replenishment_plan": ("补货计划", "补货", "到货时间"),
    "stock_as_of": ("库存时间", "库存快照", "stock as of"),
    "product_link": ("产品链接", "链接", "url"),
    "product_color": ("颜色", "产品颜色", "color"),
    "product_dimensions": ("产品尺寸", "尺寸", "product size"),
    "package_dimensions": ("包装尺寸", "外箱尺寸", "package size"),
    "net_weight": ("净重", "产品重量", "net weight"),
    "gross_weight": ("毛重", "包装重量", "gross weight"),
    "pickup_ddp_price": ("ddp", "自提价", "自提ddp"),
    "dropship_price": ("一件代发", "一件代发价", "代发价"),
    "shipping_method": ("物流", "物流方式", "shipping"),
    "packaging_language": ("包装语言", "包装", "packaging"),
    "certifications": ("认证", "certification"),
    "manual_path": ("说明书", "manual"),
    "image_paths": ("图片", "image"),
    "netdisk_path": ("网盘目录", "网盘路径", "netdisk"),
    "status": ("状态", "status"),
    "ota_remark": ("备注", "奥塔表备注", "remark"),
}


def now_iso() -> str:
    return datetime.now(SHANGHAI).isoformat()


# ---------------------------------------------------------------------------
# Network disk
# ---------------------------------------------------------------------------


def check_access(root: str, timeout: float = 5.0, authenticate: bool = False) -> dict[str, Any]:
    """Check read access to the netdisk root, bounded by ``timeout``.

    A SMB share that is unreachable can hang ``os.listdir`` for a long time
    (Windows retries aggressively).  The listing therefore runs in a worker
    thread and is abandoned after ``timeout`` seconds, so a dead share turns
    into a normal "not accessible" result instead of a frozen run.
    """
    result = {"root": root, "accessible": False, "entries": [], "error": None, "checked_at": now_iso()}
    if not root:
        result["error"] = "未配置网盘根目录"
        return result
    if authenticate:
        # Only an explicit setup/verify command should unlock credentials: a
        # background run must never block on a passphrase prompt.
        try:
            auth = ensure_connection()
            result["authenticated"] = bool(auth.get("connected"))
            if auth.get("error"):
                result["auth_error"] = auth["error"]
        except Exception as exc:
            result["auth_error"] = f"{type(exc).__name__}: {exc}"

    def _list() -> list[str]:
        return sorted(os.listdir(root))

    try:
        import threading

        # A daemon thread is used (not ThreadPoolExecutor): leaving a pool
        # context waits for the worker, which would defeat the timeout.
        box: dict[str, Any] = {}

        def _worker() -> None:
            try:
                box["entries"] = _list()
            except BaseException as exc:  # noqa: BLE001 - reported below
                box["error"] = exc

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            result["error"] = f"网盘响应超时（>{timeout:.0f}s），已跳过；请检查共享是否可访问"
            return result
        if "error" in box:
            raise box["error"]
        result["accessible"] = True
        result["entries"] = list(box.get("entries") or [])[:50]
    except PermissionError:
        result["error"] = "Permission denied：网盘权限未开通或当前账号无访问权"
    except FileNotFoundError:
        result["error"] = "网盘路径不存在或未映射"
    except OSError as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


# 区域 → 网盘国家文件夹后缀（对应「供应商图片（德国）」这类顶层目录）
REGION_TO_COUNTRY = {
    "美国": "美国", "US": "美国", "USA": "美国",
    "欧洲": "德国", "EU": "德国", "德国": "德国", "DE": "德国",
    "英国": "英国", "UK": "英国",
    "法国": "法国", "FR": "法国",
    "西班牙": "西班牙", "ES": "西班牙",
    "葡萄牙": "葡萄牙", "PT": "葡萄牙",
}


def country_folder(region: str) -> str:
    """区域 → 「供应商图片（国家）」顶层目录名；未知区域回退到无国家后缀。"""
    text = str(region or "").strip()
    country = REGION_TO_COUNTRY.get(text) or REGION_TO_COUNTRY.get(text.upper()) or ""
    return f"供应商图片（{country}）" if country else "供应商图片"


# 开发在资料整理群/运营部-后端直接发的原始文件（产品资料模版.et、整包 zip 等）。
# 用户指定：放在 \\192.0.2.42\示例企业\AI\开发原始文件\ 下，不再按
# 国家/类目/供应商/SKU 分层——原始件是「开发给的那一包」，和整理后的
# SKU 资料分开存，方便日后逐包核对。
RAW_SUBDIR = ("AI", "开发原始文件")
# AI 整理后的成品目录：和「开发原始文件」同级（2026-11-13 用户要求）
# 结构：\示例企业\AI\AI整理\{类目}\{供应商缩写}\{SKU}\{文件}
MANAGED_SUBDIR = ("AI", "AI整理")


def netdisk_target(root: str, category: str, supplier_code: str, sku: str, filename: str = "",
                   region: str = "", raw: bool = False) -> str:
    """按同事标准归档结构：供应商图片（国家）/ 类目 / 供应商代码 / SKU / 文件。

    原始规则「国家-类目-新建（供应商代码）-SKU」里的国家层由批次 region 推导。
    raw=True 时走「<root>\\AI\\开发原始文件\\文件」，用于开发直接发的原始件。
    """
    if raw:
        parts = [root.rstrip("\\/")] + list(RAW_SUBDIR)
        if filename:
            parts.append(Path(filename).name)
        return "\\".join(parts)

    category = text(category) or "未分类"
    supplier_code = text(supplier_code) or "UNKNOWN"
    sku = text(sku) or "UNKNOWN"
    # AI 整理后的成品：\...\AI\AI整理\类目\供应商\SKU\文件
    # （原来放「供应商图片（国家）」，2026-11-13 用户要求挪到 AI 文件夹下，与开发原始文件同级）
    parts = [root.rstrip("\\/")] + list(MANAGED_SUBDIR) + [category, supplier_code, sku]
    if filename:
        parts.append(Path(filename).name)
    return "\\".join(parts)


def build_manifest(
    run: dict[str, Any],
    root: str,
    *,
    staging_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Build a rename-and-place manifest following the SKU naming rules.

    Images become ``SKU-1.jpg`` ... with the front white image first and the
    dimension drawing last.  PDFs become ``SKU-manual.pdf`` / ``SKU-ETL.pdf``;
    videos become ``SKU-video.mp4``.  Every file for one SKU goes into the same
    ``<supplier_code>/<sku>`` folder.
    """
    manifest: list[dict[str, Any]] = []
    staging = Path(staging_dir) if staging_dir else (state_home() / "reports" / "naming_staging")
    for batch in run.get("batches") or []:
        if batch.get("unassigned"):
            continue
        # 开发在群里直接发的原始件（产品资料模版.et、整包 zip 等）不属于任何 SKU，
        # 单独走 \\192.0.2.42\示例企业\AI\开发原始文件\，不与整理后的 SKU 资料混放。
        for src in batch.get("raw_files") or []:
            src_path = str(src or "").strip()
            if not src_path:
                continue
            manifest.append({
                "batch_id": batch.get("batch_id"),
                "supplier_code": batch.get("supplier_code") or "",
                "sku": "",
                "source": src_path,
                "target": netdisk_target(root, "", "", "", Path(src_path).name, raw=True),
                "original_name": Path(src_path).name,
                "target_name": Path(src_path).name,
                "status": "planned",
                "raw": True,
            })
        for sku in batch.get("skus") or []:
            plan = naming.plan_sku_files(sku, staging)
            sku["naming"] = plan
            for item in plan.get("files") or []:
                source = str(item.get("source") or "")
                if not source:
                    continue
                target_name = str(item.get("target_name") or Path(source).name)
                target = netdisk_target(
                    root,
                    batch.get("category") or "",
                    batch.get("supplier_code") or "",
                    sku.get("sku") or "",
                    target_name,
                    region=batch.get("region") or "",
                )
                manifest.append({
                    "batch_id": batch.get("batch_id"),
                    "supplier_code": batch.get("supplier_code") or "",
                    "sku": sku.get("sku") or "",
                    "category": batch.get("category") or "",
                    "source": source,
                    "original_source": item.get("original_source") or source,
                    "target": target,
                    "file_name": target_name,
                    "original_name": item.get("original_name") or Path(source).name,
                    "role": item.get("role") or "",
                    "order": item.get("order") or 0,
                    "issues": item.get("issues") or [],
                    "naming_status": "planned" if not item.get("issues") else "review",
                    "byte_size": None,
                    "sha256": sha256_file(source) if source else None,
                    "action": "copy",
                    "status": "planned",
                })
    return manifest


def apply_manifest(manifest: Iterable[dict[str, Any]], *, confirm_write: bool = False) -> dict[str, Any]:
    items = list(manifest)
    result = {"requested": len(items), "copied": 0, "skipped": 0, "failed": 0, "items": [], "started_at": now_iso()}
    if not confirm_write:
        result["error"] = "未提供 --confirm-write；只生成清单，不写入网盘"
        return result
    auth = ensure_connection()
    if not auth.get("connected"):
        result["error"] = auth.get("error") or "网盘认证失败"
        return result
    for item in items:
        source = Path(str(item.get("source") or ""))
        target = Path(str(item.get("target") or ""))
        entry = dict(item)
        try:
            if not source.exists():
                entry.update({"status": "failed", "error": "源文件不存在"})
                result["failed"] += 1
            elif target.exists() and target.stat().st_size == source.stat().st_size:
                entry.update({"status": "skipped", "error": "同名同大小文件已存在"})
                result["skipped"] += 1
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                entry.update({"status": "copied", "sha256": sha256_file(target)})
                result["copied"] += 1
        except PermissionError:
            entry.update({"status": "failed", "error": "Permission denied：网盘写入权限不足"})
            result["failed"] += 1
        except OSError as exc:
            entry.update({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
            result["failed"] += 1
        result["items"].append(entry)
    result["finished_at"] = now_iso()
    return result


# ---------------------------------------------------------------------------
# Ota table
# ---------------------------------------------------------------------------


def _normalize_header(value: object) -> str:
    raw = str(value or "").strip().lower()
    return "".join(ch for ch in raw if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def _header_map(row: Iterable[object]) -> dict[int, str]:
    mapping: dict[int, str] = {}
    pairs: list[tuple[str, str]] = []
    for key, synonyms in OTA_SYNONYMS.items():
        for synonym in synonyms:
            candidate = _normalize_header(synonym)
            if candidate:
                pairs.append((candidate, key))
    # Longest synonym first: "包装尺寸" must win over the generic "尺寸".
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    for column, value in enumerate(row):
        header = _normalize_header(value)
        if not header:
            continue
        exact = next((key for synonym, key in pairs if header == synonym), None)
        if exact:
            mapping[column] = exact
            continue
        for synonym, key in pairs:
            if synonym and synonym in header:
                mapping[column] = key
                break
    return mapping


def _cell_value(value: object) -> Any:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def build_ota_rows(run: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for batch in run.get("batches") or []:
        if batch.get("unassigned"):
            continue
        for sku in batch.get("skus") or []:
            fields = sku.get("fields") or {}
            image_paths = [
                str(item.get("file_path") or "")
                for item in (sku.get("media") or [])
                if item.get("category") == "image" and item.get("sender_role") == "supplier"
            ]
            row = {
                "supplier_code": batch.get("supplier_code") or "",
                "supplier_name": batch.get("supplier_name") or fields.get("supplier_name") or "",
                "batch_no": batch.get("batch_no") or "",
                "sku": sku.get("sku") or "",
                "category": batch.get("category") or fields.get("category") or "",
                "region": batch.get("region") or fields.get("region") or "",
                "platform": batch.get("platform") or fields.get("platform") or "",
                "owner": "Memberdcc74",
                "priority_level": batch.get("priority") or 3,
                "stock": fields.get("stock"),
                "replenishment_plan": fields.get("replenishment_plan") or "",
                "stock_as_of": batch.get("data_cutoff") or "",
                "product_link": fields.get("product_link") or "",
                "product_color": "、".join(fields.get("product_color") or []) if isinstance(fields.get("product_color"), list) else (fields.get("product_color") or ""),
                "product_dimensions": fields.get("product_dimensions") or "",
                "package_dimensions": fields.get("package_dimensions") or "",
                "net_weight": fields.get("net_weight") or "",
                "gross_weight": fields.get("gross_weight") or "",
                "pickup_ddp_price": fields.get("pickup_ddp_price") or "",
                "dropship_price": fields.get("dropship_price") or "",
                "shipping_method": fields.get("shipping_method") or "",
                "packaging_language": fields.get("packaging_language") or "",
                "certifications": "、".join(fields.get("certifications") or []) if isinstance(fields.get("certifications"), list) else (fields.get("certifications") or ""),
                "manual_path": "、".join(fields.get("manual_path") or []) if isinstance(fields.get("manual_path"), list) else (fields.get("manual_path") or ""),
                "image_paths": "\n".join(image_paths),
                "netdisk_path": sku.get("netdisk_path") or "",
                "status": sku.get("status") or "整理中",
                "ota_remark": sku.get("ota_remark") or "",
                "evidence": sku.get("task_id") or "",
            }
            # SOP: if the row is filled while still being organized, the
            # category cell must say "整理中".
            if row["status"] == "整理中" and not row["category"]:
                row["category"] = "整理中"
            price_calc = sku.get("price_calculation") or {}
            if price_calc.get("status") == "calculated":
                note = f"DDP候选 {price_calc.get('ddp')}（{price_calc.get('formula')}，待财务确认）"
                row["ota_remark"] = "；".join(item for item in [row.get("ota_remark"), note] if item)
            rows.append(row)
    return rows


def write_ota_draft(
    output_path: str | Path,
    rows: list[dict[str, Any]],
    *,
    source_path: str | Path | None = None,
    imported_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write an Ota draft workbook.

    If ``source_path`` is supplied (a Kingsoft export), the draft is a copy of
    that workbook with a new ``SOP草稿`` sheet and a ``导入校验`` sheet.  The
    original file is never modified.
    """
    try:
        import openpyxl  # type: ignore
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except Exception as exc:  # pragma: no cover - dependency guard
        return {"written": False, "error": f"openpyxl 不可用：{type(exc).__name__}"}

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "output": str(output),
        "source": str(source_path) if source_path else None,
        "row_count": len(rows),
        "sheet": "SOP草稿",
        "imported": imported_meta or {},
    }
    if source_path and Path(source_path).exists():
        workbook = openpyxl.load_workbook(source_path)
        # Remove a previous draft sheet so re-runs are idempotent.
        for name in ("SOP草稿", "导入校验"):
            if name in workbook.sheetnames:
                del workbook[name]
    else:
        workbook = openpyxl.Workbook()
        if "Sheet" in workbook.sheetnames:
            del workbook["Sheet"]

    sheet = workbook.create_sheet("SOP草稿")
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(color="FFFFFF", bold=True)
    for index, (key, header, width) in enumerate(OTA_COLUMNS, start=1):
        cell = sheet.cell(row=1, column=index, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        sheet.column_dimensions[get_column_letter(index)].width = width
    for row_index, row in enumerate(rows, start=2):
        for column, (key, _header, _width) in enumerate(OTA_COLUMNS, start=1):
            cell = sheet.cell(row=row_index, column=column, value=_cell_value(row.get(key)))
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(OTA_COLUMNS))}{max(1, len(rows) + 1)}"

    check = workbook.create_sheet("导入校验")
    check.append(["项目", "值"])
    check.append(["生成时间", now_iso()])
    check.append(["草稿行数", len(rows)])
    check.append(["来源文件", str(source_path) if source_path else "未提供金山导出文件"])
    if imported_meta:
        for key, value in imported_meta.items():
            check.append([key, str(value)])
    check.append(["写入规则", "只写 SOP草稿 工作表；原始导出文件保持不变；需人工核对后导入金山在线表"])
    check.column_dimensions["A"].width = 24
    check.column_dimensions["B"].width = 80

    workbook.save(output)
    meta["written"] = True
    meta["bytes"] = output.stat().st_size if output.exists() else 0
    return meta


def inspect_ota_export(path: str | Path) -> dict[str, Any]:
    """Read a Kingsoft-exported Ota workbook and describe its header mapping."""
    target = Path(path)
    result: dict[str, Any] = {"path": str(path), "exists": target.exists(), "sheets": [], "header_row": None, "mapping": {}, "rows": [], "error": None}
    if not target.exists():
        result["error"] = "文件不存在"
        return result
    try:
        import openpyxl  # type: ignore
        workbook = openpyxl.load_workbook(target, data_only=True, read_only=True)
    except Exception as exc:
        result["error"] = f"无法打开：{type(exc).__name__}"
        return result
    for sheet in workbook.worksheets:
        rows = list(sheet.iter_rows(min_row=1, max_row=min(sheet.max_row or 0, 300), values_only=True))
        best_row = None
        best_map: dict[int, str] = {}
        for index, row in enumerate(rows[:30]):
            mapping = _header_map(row)
            if len(mapping) > len(best_map):
                best_row = index
                best_map = mapping
        if best_row is None or len(best_map) < 2:
            result["sheets"].append({"sheet": sheet.title, "header_row": None, "mapped": 0, "rows": 0})
            continue
        extracted = []
        for row in rows[best_row + 1:]:
            item = {}
            for column, key in best_map.items():
                if column < len(row) and row[column] not in (None, ""):
                    item[key] = _cell_value(row[column])
            if item.get("sku"):
                extracted.append(item)
        result["sheets"].append({"sheet": sheet.title, "header_row": best_row + 1, "mapped": len(best_map), "rows": len(extracted)})
        if len(best_map) > len(result["mapping"]):
            result["header_row"] = best_row + 1
            result["mapping"] = {key: get_column_letter_for(column) for column, key in best_map.items()}
            result["rows"] = extracted
    workbook.close()
    return result


def get_column_letter_for(index: int) -> str:
    from openpyxl.utils import get_column_letter  # type: ignore
    return get_column_letter(index + 1)
