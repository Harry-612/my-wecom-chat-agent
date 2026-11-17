from __future__ import annotations

"""13-step SOP orchestrator.

The engine executes every deterministic part of the SOP and records the
result.  Anything that is a send, an external write, a financial decision, or
an unprovable fact becomes a human gate with evidence.  It never silently
guesses a value.
"""

import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterable

from .config import Settings
from .conversations import build_conversations
from .db import connect
from .netdisk_ota import (
    OTA_COLUMNS,
    build_manifest,
    build_ota_rows,
    check_access,
    netdisk_target,
    now_iso,
    write_ota_draft,
)
from .sop_extract import (
    FIELD_LABELS,
    build_batches,
    check_url,
    detect_changes,
    extract_fields,
    flatten_messages,
    inspect_media,
    load_supplier_directory,
    normalize_text,
    parse_excel_file,
)
from .sop_rules import (
    arkswift_price,
    doba_price,
    giga_eu_price,
    check_certification,
    check_color,
    check_dimensions,
    check_link,
    check_manual,
    check_packaging_language,
    check_price,
    check_sku,
    check_stock,
    check_weight,
    format_dimensions,
    format_weight,
    inspect_image,
    money,
    parse_dimensions,
    parse_weight,
    sha256_file,
    text,
    to_float,
)

SHANGHAI = timezone(timedelta(hours=8))

STEPS: list[dict[str, Any]] = [
    {"seq": 1, "title": "确认合作信息与供应商基础资料", "level": "auto", "execution": "自动提取 + 人工确认收款/合作"},
    {"seq": 2, "title": "创建分组并建立整理任务", "level": "assisted", "execution": "自动建立批次/SKU 任务，群聊边界人工确认"},
    {"seq": 3, "title": "核对产品、包装尺寸与重量", "level": "assisted", "execution": "自动比对，冲突/缺失转人工"},
    {"seq": 4, "title": "核对库存与补货计划", "level": "assisted", "execution": "自动判定阈值/过期，运营分支转人工"},
    {"seq": 5, "title": "建立并检查供应商资料群", "level": "assisted", "execution": "自动核验群成员，建群/加人转人工"},
    {"seq": 6, "title": "整理 Ota 表并进行表内校验", "level": "assisted", "execution": "自动生成草稿和字段校验，写入金山表转人工"},
    {"seq": 7, "title": "整理产品图片和目录文件", "level": "assisted", "execution": "自动检查格式/像素/比例/白底，删除/覆盖转人工"},
    {"seq": 8, "title": "向供应商补充询问并追踪回复", "level": "assisted", "execution": "自动生成追问草稿，发送转人工"},
    {"seq": 9, "title": "核对产品链接、认证与说明书", "level": "assisted", "execution": "自动检查链接/PDF/同款，认证适用性转人工"},
    {"seq": 10, "title": "更新库存、价格与物流信息", "level": "assisted", "execution": "自动计算候选价格，最终价格转财务"},
    {"seq": 11, "title": "上传资料并生成上传清单", "level": "assisted", "execution": "自动生成清单/哈希，网盘写入转人工"},
    {"seq": 12, "title": "通知运营并记录特殊事项", "level": "assisted", "execution": "自动生成通知草稿，发送转人工"},
    {"seq": 13, "title": "每天下班前填写后端日志并回填新品对接确认表", "level": "assisted", "execution": "自动生成日志草稿，写入金山表转人工"},
]

STEP_STATUS_LABELS = {
    "completed": "已自动完成",
    "action_required": "待人工确认",
    "blocked": "阻塞",
    "pending": "待执行",
}

SOP_SCHEMA = """
CREATE TABLE IF NOT EXISTS sop_runs (
    run_id TEXT PRIMARY KEY,
    generated_at TEXT NOT NULL,
    data_cutoff TEXT,
    summary_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sop_tasks (
    task_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    supplier_code TEXT,
    sku TEXT,
    status TEXT,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sop_gates (
    gate_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    batch_id TEXT,
    step INTEGER,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT,
    evidence_json TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution TEXT
);
CREATE TABLE IF NOT EXISTS sop_snapshots (
    snapshot_key TEXT PRIMARY KEY,
    captured_at TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sop_changes (
    change_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    batch_id TEXT,
    supplier_code TEXT,
    sku TEXT,
    field TEXT,
    old_value TEXT,
    new_value TEXT,
    summary TEXT,
    status TEXT,
    evidence_json TEXT,
    detected_at TEXT
);
"""


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _digest(*parts: object) -> str:
    raw = "|".join(str(part or "") for part in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _max_time(messages: Iterable[dict[str, Any]]) -> str | None:
    values = [str(message.get("time")) for message in messages if message.get("time")]
    return max(values) if values else None


def _as_list(value: Any) -> list[Any]:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _display(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "、".join(_display(item) for item in value if _display(item))
    if isinstance(value, dict):
        return _json(value)
    return str(value)


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _status_rank(status: str) -> int:
    return {"blocked": 0, "action_required": 1, "pending": 2, "completed": 3}.get(status, 9)


def _aggregate_status(statuses: Iterable[str]) -> str:
    values = list(statuses)
    if not values:
        return "pending"
    if all(value == "completed" for value in values):
        return "completed"
    if any(value == "action_required" for value in values):
        return "action_required"
    if any(value == "blocked" for value in values):
        return "blocked"
    return "pending"


def ensure_sop_schema(conn: Any) -> None:
    conn.executescript(SOP_SCHEMA)
    conn.commit()


# ---------------------------------------------------------------------------
# Gate / question helpers
# ---------------------------------------------------------------------------


def make_gate(
    *,
    batch: dict[str, Any],
    step: int,
    kind: str,
    title: str,
    detail: str,
    evidence: list[dict[str, Any]] | None = None,
    sku: str = "",
    key: str = "",
) -> dict[str, Any]:
    gate_id = "G-" + _digest(batch.get("batch_id"), step, kind, title, sku, key)
    gate = {
        "gate_id": gate_id,
        "batch_id": batch.get("batch_id"),
        "supplier_code": batch.get("supplier_code") or "",
        "sku": sku,
        "step": step,
        "kind": kind,
        "title": title,
        "detail": detail,
        "evidence": (evidence or [])[:5],
        "status": "pending",
        "created_at": now_iso(),
    }
    # Who this item should be raised with (supplier / developer / operations / employee).
    from .roles import gate_target_role

    gate["ask_role"] = gate_target_role(gate)
    return gate


RULE_TO_FIELD = {
    "sku_no_chinese": "sku",
    "stock": "stock",
    "stock_zero": "stock",
    "stock_lt_50": "stock",
    "stock_lt_50_building": "stock",
    "stock_lt_50_ladder": "stock",
    "stock_stale": "stock",
    "weight_logic": "net_weight",
    "dimension_consistency": "product_dimensions",
    "price_presence": "pickup_ddp_price",
    "price_relation": "pickup_ddp_price",
    "product_link": "product_link",
    "product_color": "product_color",
    "packaging_language": "packaging_language",
    "certification": "certifications",
    "manual_format": "manual_path",
    "category_confirmation": "category",
    "region_confirmation": "region",
    "shipping_method": "shipping_method",
    "unit_price": "unit_price",
    "freight": "freight",
    "price_calculation": "pickup_ddp_price",
    "required_images": "image_paths",
    "dimension_image": "image_paths",
    "image_compliance": "image_paths",
    "image_quantity": "image_paths",
}

QUESTION_TEMPLATES = {
    "stock": "请提供 {sku} 的最新库存数量、库存日期，以及是否有补货计划（无补货请明确说明）。",
    "replenishment_plan": "请确认 {sku} 的补货数量、预计到货时间和补货频率。",
    "net_weight": "请确认 {sku} 的净重和毛重（含单位）；目前重量数据缺失或不合理。",
    "gross_weight": "请确认 {sku} 的净重和毛重（含单位）；目前重量数据缺失或不合理。",
    "product_dimensions": "请提供 {sku} 的产品尺寸（长*宽*高，含单位）。",
    "package_dimensions": "请提供 {sku} 的包装尺寸（长*宽*高，含单位）。",
    "pickup_ddp_price": "请提供 {sku} 的自提 DDP 价格，并确认是否已包含全部费用、是否支持 FedEx/UPS。",
    "dropship_price": "请提供 {sku} 的一件代发价格/预估运费，并确认是否固定、是否可打面单、面单是否显示 PO 号、1 天内能否给追踪号。",
    "product_link": "请提供 {sku} 可访问的产品链接。",
    "product_color": "请确认 {sku} 可提供的产品颜色；如有多个颜色，请逐个列出颜色名称及对应 SKU。",
    "packaging_language": "请确认 {sku} 的包装是否含中文；如含中文，能否在发货时完全覆盖或更换。",
    "certifications": "请提供 {sku} 适用的认证 PDF（如 UL/ETL/CE/NSF 等），并说明认证对应的型号。",
    "manual_path": "请提供 {sku} 的英文说明书 PDF，文件名请包含 SKU。",
    "image_paths": "请提供 {sku} 的 1:1 白底图、尺寸图和场景图（JPG，像素大于 1000×1000，文件名不含中文）。",
    "shipping_method": "请确认 {sku} 的物流方式：门到门快递、卡派/零担、自提或一件代发，以及可发货国家。",
    "unit_price": "请提供 {sku} 的产品单价（含币种）和对应国家的物流费/运费。",
    "freight": "请提供 {sku} 对应国家的物流费/运费，并说明是否为预估。",
    "product_dimensions_conflict": "请核对 {sku} 的产品尺寸与包装尺寸：包装尺寸不能小于产品尺寸，请提供准确数据。",
    "weight_conflict": "请核对 {sku} 的净重/毛重：毛重应大于净重，请提供准确数据。",
    "manual_mismatch": "请确认提供的说明书是否对应 {sku}；文件名未包含该 SKU，需补充对应型号的英文说明书。",
    "cert_mismatch": "请确认提供的认证文件是否对应 {sku}；文件名未包含该 SKU，需补充对应型号的认证。",
}


def question_for(check: dict[str, Any], sku: str) -> str | None:
    rule = str(check.get("rule") or "")
    if rule in {"sku_no_chinese", "stock_zero", "stock_lt_50_ladder"}:
        return None
    if rule.startswith("dimension_consistency"):
        return QUESTION_TEMPLATES["product_dimensions_conflict"].format(sku=sku)
    if rule == "weight_logic":
        return QUESTION_TEMPLATES["weight_conflict"].format(sku=sku)
    if rule.startswith("image_"):
        return QUESTION_TEMPLATES["image_paths"].format(sku=sku)
    if rule == "manual_format":
        return QUESTION_TEMPLATES["manual_mismatch"].format(sku=sku) if check.get("status") == "review" else QUESTION_TEMPLATES["manual_path"].format(sku=sku)
    if rule == "certification":
        return QUESTION_TEMPLATES["cert_mismatch"].format(sku=sku) if check.get("status") == "review" else QUESTION_TEMPLATES["certifications"].format(sku=sku)
    field = str(check.get("field") or "")
    template = QUESTION_TEMPLATES.get(field)
    return template.format(sku=sku) if template else None


# ---------------------------------------------------------------------------
# Batch / SKU assembly
# ---------------------------------------------------------------------------


def _infer_priority(messages: list[dict[str, Any]]) -> tuple[int, str]:
    joined = "\n".join(normalize_text(message.get("text") or "") for message in messages)
    if re.search(r"加急|紧急|特急", joined):
        return 1, "消息中出现“加急/紧急”，按 SOP 等级 1"
    if re.search(r"优先整理|优先", joined):
        return 2, "消息中出现“优先”，按 SOP 等级 2"
    return 3, "未取得 H 列等级，默认按等级 3；需运营核对"


def _supplier_name_for(batch: dict[str, Any], fields: dict[str, Any], directory: dict[str, Any]) -> str:
    value = fields.get("supplier_name")
    if value:
        return str(value)
    hint = str(batch.get("supplier_name_hint") or "").strip()
    if hint:
        return hint
    record = directory["by_code"].get(str(batch.get("supplier_code") or "").upper())
    if record:
        return str(record.get("supplier_name") or record.get("name") or "")
    return ""


def _batch_messages(
    batch: dict[str, Any],
    conversations: list[dict[str, Any]],
    all_messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    roomid = str(batch.get("roomid") or "")
    # 开发在内部工作群（资料整理群/运营部-后端）发的批次声明，只能当「线索」：
    # 那个群里混着几十家供应商的消息，拿它当资料会把全库 SKU 串到这一个批次上
    # （2026-11-09 GBSUC20000104 实测串了 35 个不相干 SKU）。
    if batch.get("internal_group"):
        return []
    # 批次时间窗口：[本批声明时间, 下一批声明时间)。
    # 没有这个窗口，同一个群里的多个批次会共用全部消息——老批次的
    # 尺寸/库存会被新批次抢走（实测 3 个批次的库存全变成第一个的 100）。
    win_start = str(batch.get("source_time") or "")
    win_end = str(batch.get("window_end") or "")
    selected: list[dict[str, Any]] = []
    if roomid:
        for conversation in conversations:
            if str(conversation.get("conversation_id")) == f"group:{roomid}":
                for message in conversation.get("messages") or []:
                    mtime = str(message.get("time") or "")
                    if win_start and mtime and mtime < win_start:
                        continue
                    if win_end and mtime and mtime >= win_end:
                        continue
                    item = dict(message)
                    item["_conversation_id"] = conversation.get("conversation_id")
                    item["_display_name"] = conversation.get("display_name")
                    item["roomid"] = roomid
                    selected.append(item)
    # Add internal ops messages that mention this supplier code / name / batch / SKU.
    # 私聊（roomid 为空）里的关键信息——比如开发私聊告知收款账号、合作方式——
    # 只要提到供应商名或代码，就要并入该批次的上下文，否则待办永远判不出来。
    supplier_code = str(batch.get("supplier_code") or "")
    supplier_name = str(batch.get("supplier_name") or batch.get("supplier_name_hint") or "")
    batch_no = str(batch.get("batch_no") or "")
    skus = [str(sku) for sku in batch.get("skus") or []]
    for message in all_messages:
        channel = str(message.get("_channel") or "")
        # 只认真实私聊：转发记录（forwarded_record）和系统记录不是独立消息源，
        # 它们没有 roomid，若不排除会被整批当成私聊并入，污染字段提取。
        if channel and channel != "direct":
            continue
        if roomid and str(message.get("roomid") or "") == roomid:
            continue
        raw = normalize_text(message.get("text") or "")
        if not raw:
            continue
        hit_code = bool(supplier_code) and re.search(
            rf"\b{re.escape(supplier_code)}\b", raw, re.IGNORECASE
        )
        hit_name = len(supplier_name) >= 2 and supplier_name in raw
        hit_batch = bool(batch_no) and batch_no in raw
        hit_sku = any(sku.lower() in raw.lower() for sku in skus)
        if hit_code or hit_name or hit_batch or hit_sku:
            selected.append(message)
    # Deduplicate and sort.
    dedup: dict[tuple[str, str], dict[str, Any]] = {}
    for message in selected:
        dedup[(str(message.get("source_msgid") or ""), str(message.get("path") or "$"))] = message
    return sorted(dedup.values(), key=lambda item: (item.get("msgtime") or 0, item.get("path") or ""))


def _evidence_for(
    messages: list[dict[str, Any]],
    skus: list[str] | None = None,
    keywords: list[str] | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Pick the messages that actually justify one audit item.

    Previously every gate on a batch shared ``batch["evidence"]`` (often the
    first message of the batch), so all items looked identical.  This helper
    matches the item's SKUs and field keywords against the batch messages and
    falls back to the most recent messages only when nothing matches.
    """
    sku_list = [str(item).strip().casefold() for item in (skus or []) if str(item).strip()]
    keyword_list = [str(item).strip() for item in (keywords or []) if str(item).strip()]

    def _score(message: dict[str, Any]) -> int:
        text = str(message.get("text") or "").casefold()
        score = 0
        for sku in sku_list:
            if sku and sku in text:
                score += 3
        for keyword in keyword_list:
            if keyword and keyword.casefold() in text:
                score += 2
        return score

    scored = [(_score(message), message) for message in messages or []]
    hits = [message for score, message in scored if score > 0]
    if not hits:
        # Nothing matched.  Returning the "latest few" here would make every
        # audit item on the batch cite the same messages, which is exactly the
        # problem this function exists to fix.  An empty list is honest: the
        # UI then says "no directly related message".
        return []
    hits = sorted(hits, key=lambda item: str(item.get("time") or ""))[-limit:]
    result: list[dict[str, Any]] = []
    for message in hits:
        result.append({
            "msgid": message.get("msgid"),
            "path": message.get("path") or "$",
            "time": message.get("time"),
            "sender": message.get("sender"),
            "role": message.get("role"),
            "conversation": message.get("conversation"),
            "text": str(message.get("text") or "")[:500],
        })
    return result


def _sku_aliases(sku: str) -> list[str]:
    """SKU 的常见叫法：全名 + 短名。

    供应商常把 PMZV-J45 简写成 A01，只说全名会匹配不上。
    """
    out = [sku]
    if "-" in sku:
        tail = sku.split("-", 1)[1]
        if len(tail) >= 2:
            out.append(tail)
    return out


def _slice_text_for_sku(raw: str, sku: str, all_skus: list[str]) -> str:
    """从一句话里剔掉「别的 SKU + 它的数值」，只留当前 SKU 的部分。

    供应商习惯一条消息报完所有款：
        「库存：A01 1200 台，A02 800 台，A03 只有 35 台」
    整句喂给提取函数时，三个 SKU 会抢到同一个数字。先按 SKU 把句子切开，
    每个 SKU 只看属于自己的那一段。

    做法：把「其他 SKU 名 + 紧随的数字（含单位）」整段删掉，再把当前 SKU 名也去掉，
    剩下的句子就只描述当前 SKU 了。别名（短名 A01）一并处理。
    """
    import re as _re

    if not raw or not sku:
        return raw
    mine = set(a.upper() for a in _sku_aliases(sku))
    out = raw
    for other in all_skus:
        if not other:
            continue
        if any(a.upper() in mine for a in _sku_aliases(other)):
            continue
        for alias in _sku_aliases(other):
            # 删「其他 SKU + 它后面到下一个标点之间的内容」。
            # 原来的写法只删「SKU + 数字」，像「X2 黑色」这种描述删不掉，
            # 结果两个 SKU 都拿到全部颜色。
            out = _re.sub(
                _alias_pattern(alias) + r"[^，,；;。\n]*[，,；;。]?",
                " ",
                out,
            )
    for alias in _sku_aliases(sku):
        out = _re.sub(_alias_pattern(alias), " ", out)
    return out


def _alias_pattern(alias: str) -> str:
    """匹配 SKU 别名，但要求两侧不是字母数字。

    必须卡边界，否则短名会被当成子串误删：
    删 X1 时如果不管边界，尺寸 "480x160" 里的 "x1" 会被吃掉，160 变成 60。
    这也是之前 X2 拿到 X1 尺寸的原因。
    """
    import re as _re

    return r"(?<![A-Za-z0-9])" + _re.escape(alias) + r"(?![A-Za-z0-9])"


def _sku_from_excel(rows: list[dict[str, Any]], sku: str) -> dict[str, Any] | None:
    """在 Excel 行里找某个 SKU 的记录，优先返回字段最全的那一行。

    供应商可能发多个版本的参数表（如「10.26 版」「新版」），旧版常只有
    SKU 编号、新版才有尺寸重量。按出现顺序取第一行会拿到字段最空的旧版，
    导致尺寸重量丢失。这里改成按「非空字段数」取最全的一行。
    """
    best: dict[str, Any] | None = None
    best_filled = -1
    target = sku.strip().casefold()
    for row in rows:
        if str(row.get("sku") or "").strip().casefold() != target:
            continue
        filled = sum(1 for k, v in row.items() if k not in {"_sheet", "_file"} and v not in (None, ""))
        if filled > best_filled:
            best_filled = filled
            best = row
    return best


def _merge_sku_fields(batch_fields: dict[str, Any], excel_row: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, str]]:
    fields = dict(batch_fields)
    origin = {key: "message" for key in fields}
    if not excel_row:
        return fields, origin
    numeric_keys = {
        "stock", "pickup_ddp_price", "dropship_price", "net_weight", "gross_weight",
        "product_dimensions", "package_dimensions", "product_color", "product_link",
        "packaging_language", "certifications", "category",
    }
    for key in numeric_keys:
        value = excel_row.get(key)
        if not _is_empty(value):
            fields[key] = value
            origin[key] = "excel"
    return fields, origin


def _image_checks(media: list[dict[str, Any]], sku: str) -> list[dict[str, Any]]:
    supplier_images = [item for item in media if item.get("category") == "image" and item.get("sender_role") == "supplier"]
    product_images = [item for item in supplier_images if item.get("product_candidate")]
    white_images = [item for item in product_images if item.get("white_background")]
    dimension_images = [
        item for item in supplier_images
        if "尺寸" in str(item.get("file_name") or "") or "dimension" in str(item.get("file_name") or "").lower()
        or (item.get("width") and item.get("height") and item["width"] / max(1, item["height"]) >= 2.0)
    ]
    checks: list[dict[str, Any]] = []
    if not supplier_images:
        checks.append({
            "rule": "required_images", "field": "image_paths", "label": "必需图片",
            "status": "missing", "severity": "block",
            "detail": "未发现供应商提供的图片（白底图/尺寸图/场景图）",
        })
        return checks
    if not product_images:
        checks.append({
            "rule": "required_images", "field": "image_paths", "label": "白底产品图",
            "status": "missing", "severity": "block",
            "detail": "没有检测到 JPG、像素 >1000×1000、1:1 的候选产品图",
        })
    else:
        checks.append({
            "rule": "required_images", "field": "image_paths", "label": "白底产品图",
            "status": "pass" if white_images else "review", "severity": "block",
            "detail": f"候选产品图 {len(product_images)} 张，白底候选 {len(white_images)} 张",
        })
    checks.append({
        "rule": "dimension_image", "field": "image_paths", "label": "尺寸图",
        "status": "pass" if dimension_images else "missing", "severity": "review",
        "detail": f"检测到 {len(dimension_images)} 张尺寸图候选" if dimension_images else "未检测到尺寸图；需人工确认或向供应商补要",
    })
    non_compliant = []
    for item in supplier_images:
        for check in item.get("checks") or []:
            if check.get("status") in {"fail", "review"}:
                non_compliant.append(f"{item.get('file_name')}: {check.get('label')} - {check.get('detail')}")
    checks.append({
        "rule": "image_compliance", "field": "image_paths", "label": "图片合规",
        "status": "review" if non_compliant else "pass", "severity": "review",
        "detail": "；".join(non_compliant[:6]) if non_compliant else "图片格式/像素/比例/文件名检查通过",
    })
    if len(supplier_images) < 3:
        checks.append({
            "rule": "image_quantity", "field": "image_paths", "label": "图片数量",
            "status": "review", "severity": "review",
            "detail": f"供应商图片仅 {len(supplier_images)} 张，可能不足（白底+尺寸+场景）",
        })
    return checks


def _media_checks(media: list[dict[str, Any]], sku: str, fields: dict[str, Any]) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    manual_names = [str(item.get("file_name") or "") for item in media if item.get("category") == "manual"]
    cert_names = [str(item.get("file_name") or "") for item in media if item.get("category") == "certification"]
    if not manual_names:
        manual_names = [str(name) for name in _as_list(fields.get("manual_path")) if name]
    if not cert_names:
        cert_names = [str(name) for name in _as_list(fields.get("certifications")) if name]
    checks.append(check_manual(manual_names, sku=sku))
    checks.append(check_certification(cert_names, sku=sku))
    return checks


def build_sku_record(
    batch: dict[str, Any],
    sku: str,
    messages: list[dict[str, Any]],
    fields: dict[str, Any],
    media: list[dict[str, Any]],
    link_cache: dict[str, bool | None],
    batch_skus: list[str] | None = None,
) -> dict[str, Any]:
    for item in media:
        context = str(item.get("context_text") or "")
        mentioned = [candidate for candidate in (batch_skus or []) if candidate and candidate.lower() in context.lower()]
        if not mentioned and len(batch_skus or []) > 1:
            mentioned = list(batch_skus or [])
            item["scope_inferred"] = True
        item["sku_mentions"] = mentioned
        item["shared_across_skus"] = len(mentioned) > 1
    checks: list[dict[str, Any]] = []
    checks.append(check_sku(sku))
    stock_evidence = (fields.get("_evidence") or {}).get("stock") or []
    stock_as_of = str(stock_evidence[0].get("time")) if stock_evidence and stock_evidence[0].get("time") else batch.get("data_cutoff")
    checks.append(check_stock(
        fields.get("stock"),
        category=str(batch.get("category") or ""),
        replenishment_plan=str(fields.get("replenishment_plan") or ""),
        stock_as_of=stock_as_of,
        platform=str(batch.get("platform") or ""),
        zero_stock_decision=str(batch.get("zero_stock_decision") or "pending"),
    ))
    checks.append(check_weight(fields.get("net_weight"), fields.get("gross_weight")))
    checks.append(check_dimensions(fields.get("product_dimensions"), fields.get("package_dimensions")))
    checks.append(check_price(fields.get("pickup_ddp_price"), fields.get("dropship_price")))
    price_calc = calculate_price(batch, fields)
    if price_calc.get("status") == "calculated":
        checks.append({
            "rule": "price_calculation", "field": "pickup_ddp_price", "label": "价格公式计算",
            "status": "review", "severity": "review",
            "detail": f"{price_calc.get('platform')} 候选 DDP={price_calc.get('ddp')}；{price_calc.get('formula')}；最终价格需财务确认",
        })
    else:
        checks.append({
            "rule": "price_calculation",
            "field": "unit_price" if str(batch.get("platform") or "").lower() in {"doba", "arkswift", "大建", "giga"} else "platform",
            "label": "价格公式计算",
            "status": "missing", "severity": "review",
            "detail": price_calc.get("reason") or "缺少单价/运费/平台，无法计算候选价格",
        })

    link = str(fields.get("product_link") or "")
    if link not in link_cache:
        link_cache[link] = check_url(link) if link else None
    checks.append(check_link(link, link_cache.get(link)))

    colors = fields.get("product_color") if isinstance(fields.get("product_color"), list) else _as_list(fields.get("product_color"))
    color_evidence = 1 if colors and not fields.get("product_color_hint") else 0
    checks.append(check_color([str(color) for color in colors], evidence_count=color_evidence))
    checks.append(check_packaging_language(str(fields.get("packaging_language") or "")))
    checks.extend(_media_checks(media, sku, fields))
    checks.extend(_image_checks(media, sku))

    if not batch.get("category"):
        checks.append({
            "rule": "category_confirmation", "field": "category", "label": "类目",
            "status": "missing", "severity": "review", "detail": "类目无法由证据确定，需运营确认",
        })
    if not batch.get("region"):
        checks.append({
            "rule": "region_confirmation", "field": "region", "label": "国家/区域",
            "status": "missing", "severity": "review", "detail": "未确认整理哪些国家/区域",
        })
    shipping_value = str(fields.get("shipping_method") or "")
    if not shipping_value:
        checks.append({
            "rule": "shipping_method", "field": "shipping_method", "label": "物流方式",
            "status": "missing", "severity": "block", "detail": "未确认物流方式/可发货国家",
        })
    elif not re.search(r"自提|一件代发|FedEx|UPS|卡派|零担|门到门|快递|仓库", shipping_value, re.IGNORECASE):
        checks.append({
            "rule": "shipping_method", "field": "shipping_method", "label": "物流方式",
            "status": "review", "severity": "block",
            "detail": f"物流描述不完整：{shipping_value}；需确认门到门/卡派/自提/一件代发及可发货国家",
        })

    for check in checks:
        check.setdefault("sku", sku)
        check.setdefault("batch_id", batch.get("batch_id"))
        if not check.get("field"):
            check["field"] = RULE_TO_FIELD.get(str(check.get("rule") or ""), "")
        if not check.get("evidence"):
            key = str(check.get("field") or "")
            check["evidence"] = (fields.get("_evidence") or {}).get(key) or []
    gaps = [check for check in checks if check.get("status") in {"missing", "fail", "review", "exclude"}]
    blockers = [check for check in checks if check.get("status") in {"missing", "fail"} and check.get("severity") == "block"]
    exclusions = [check for check in checks if check.get("status") == "exclude"]
    if exclusions:
        status = "暂不整理"
    elif blockers:
        status = "待供应商补充"
    elif gaps:
        status = "待核对"
    else:
        status = "可上传"

    image_paths = [
        str(item.get("file_path") or "")
        for item in media
        if item.get("category") == "image" and item.get("sender_role") == "supplier"
    ]
    manual_paths = [str(item.get("file_path") or "") for item in media if item.get("category") == "manual"]
    cert_paths = [str(item.get("file_path") or "") for item in media if item.get("category") == "certification"]
    ota_remark = _ota_remark(fields, status, gaps)
    target = netdisk_target(
        "\\\\192.0.2.42\\示例企业",
        str(batch.get("category") or ""),
        str(batch.get("supplier_code") or ""),
        sku,
    )
    return {
        "task_id": f"{batch.get('batch_id')}::{sku}",
        "batch_id": batch.get("batch_id"),
        "supplier_code": batch.get("supplier_code") or "",
        "supplier_name": batch.get("supplier_name") or "",
        "sku": sku,
        "region": batch.get("region") or "",
        "platform": batch.get("platform") or "",
        "status": status,
        "priority": batch.get("priority") or 3,
        "fields": fields,
        "field_origin": fields.get("_origin") or {},
        "checks": checks,
        "gaps": gaps,
        "media": media,
        "image_paths": image_paths,
        "manual_paths": manual_paths,
        "cert_paths": cert_paths,
        "netdisk_path": target,
        "ota_remark": ota_remark,
        "price_calculation": price_calc,
        "evidence": (fields.get("_evidence") or {}),
    }


VAT_RATES = {"ES": 0.21, "FR": 0.20, "IT": 0.22, "PL": 0.23, "PT": 0.23, "RO": 0.21, "DE": 0.19}


def calculate_price(batch: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    platform = str(batch.get("platform") or fields.get("platform") or "").lower()
    region = str(batch.get("region") or fields.get("region") or "").upper()
    stock = fields.get("stock")
    if "arkswift" in platform:
        return arkswift_price(
            fields.get("unit_price"),
            fields.get("freight"),
            fee_rate=0.045,
            vat_rate=VAT_RATES.get(region, 0.0),
            stock=stock,
        )
    if "doba" in platform:
        return doba_price(
            fields.get("pickup_ddp_price"),
            fields.get("dropship_price"),
            stock=stock,
            prepaid_label=fields.get("prepaid_label"),
        )
    if "大建" in platform or "giga" in platform:
        return giga_eu_price(fields.get("unit_price"), fields.get("freight"), stock=stock)
    return {
        "platform": platform or "未确认",
        "status": "missing",
        "reason": "平台未确认（Doba/ArkSwift/大建），无法选择价格公式",
        "formula": "",
    }


def _ota_remark(fields: dict[str, Any], status: str, gaps: list[dict[str, Any]] | None = None) -> str:
    notes: list[str] = []
    gaps = gaps or []
    shipping = str(fields.get("shipping_method") or "")
    if shipping and (("FedEx" in shipping and "UPS" not in shipping) or ("UPS" in shipping and "FedEx" not in shipping)):
        notes.append("只能发FedEx或UPS其中一个快递")
    if fields.get("dropship_is_estimate"):
        notes.append("DDP为一件代发预估价格")
    if shipping and ("只能自提" in shipping or "只能一件代发" in shipping):
        notes.append("只能自提或一件代发")
    if status != "可上传":
        missing: list[str] = []
        if _is_empty(fields.get("product_link")):
            missing.append("链接")
        if any(str(gap.get("rule") or "") == "required_images" and gap.get("status") == "missing" for gap in gaps):
            missing.append("白底图")
        if any(str(gap.get("rule") or "") == "manual_format" and gap.get("status") in {"missing", "fail", "review"} for gap in gaps):
            missing.append("说明书")
        if any(str(gap.get("rule") or "") == "certification" and gap.get("status") in {"missing", "review"} for gap in gaps):
            missing.append("认证")
        if _is_empty(fields.get("stock")):
            missing.append("库存")
        need_dimension_image = any(str(gap.get("rule") or "") == "dimension_image" and gap.get("status") == "missing" for gap in gaps)
        if need_dimension_image or _is_empty(fields.get("product_dimensions")) or _is_empty(fields.get("package_dimensions")):
            missing.append("尺寸/尺寸图")
        if _is_empty(fields.get("pickup_ddp_price")) and _is_empty(fields.get("dropship_price")):
            missing.append("价格")
        if _is_empty(fields.get("product_color")):
            missing.append("颜色")
        if missing:
            notes.append("缺" + "、".join(dict.fromkeys(missing)))
    return "；".join(notes)


# ---------------------------------------------------------------------------
# Questions / notifications / daily log
# ---------------------------------------------------------------------------


def build_questions(batch: dict[str, Any], skus: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    severity_rank = {"block": 0, "review": 1}
    for sku_record in skus:
        for check in sku_record.get("gaps") or []:
            template = question_for(check, "__SKU__")
            if not template:
                continue
            field = str(check.get("field") or check.get("rule") or "")
            key = (field, template)
            group = groups.setdefault(key, {
                "skus": [],
                "check": check,
                "template": template,
                "issues": [],
                "evidence": [],
                "severity": check.get("severity") or "review",
            })
            if sku_record.get("sku") not in group["skus"]:
                group["skus"].append(sku_record.get("sku"))
            if check.get("detail") and check.get("detail") not in group["issues"]:
                group["issues"].append(check.get("detail"))
            if severity_rank.get(str(check.get("severity")), 9) < severity_rank.get(str(group["severity"]), 9):
                group["severity"] = check.get("severity")
            for evidence in check.get("evidence") or []:
                if evidence not in group["evidence"]:
                    group["evidence"].append(evidence)
    questions: list[dict[str, Any]] = []
    for (field, template), group in groups.items():
        sku_text = "、".join(str(sku) for sku in group["skus"] if sku) or "该 SKU"
        question = str(template).replace("__SKU__", sku_text)
        questions.append({
            "question_id": f"Q-{_digest(batch.get('batch_id'), field, template)}",
            "batch_id": batch.get("batch_id"),
            "supplier_code": batch.get("supplier_code") or "",
            "sku": group["skus"][0] if group["skus"] else "",
            "skus": group["skus"],
            "field": field,
            "field_label": FIELD_LABELS.get(field, group["check"].get("label") or field),
            "severity": group["severity"],
            "issue": "；".join(str(item) for item in group["issues"][:4]),
            "question": question,
            "evidence": group["evidence"][:5],
        })
    return questions


def build_question_draft(batch: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not questions:
        return None
    supplier = batch.get("supplier_name") or batch.get("supplier_code") or "供应商"
    lines = [f"@{supplier} 您好，以下缺少/需确认的资料信息麻烦提供一下："]
    for index, question in enumerate(questions, start=1):
        lines.append(f"{index}、{question['question']}")
    lines.append("麻烦尽快回复，谢谢。")
    return {
        "draft_id": f"DRAFT-{_digest(batch.get('batch_id'), 'supplier_questions')}",
        "kind": "supplier_questions",
        "batch_id": batch.get("batch_id"),
        "recipient": supplier,
        "recipient_role": "supplier",
        "roomid": batch.get("roomid") or "",
        "text": "\n".join(lines),
        "status": "draft_pending_human_confirmation",
        "send_policy": "必须由员工确认后发送；群聊需 @ 目标供应商；开发私聊不得发送供应商问题",
        "evidence": [question["question_id"] for question in questions],
    }


def build_notifications(
    batch: dict[str, Any],
    skus: list[dict[str, Any]],
    questions: list[dict[str, Any]],
    changes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    drafts: list[dict[str, Any]] = []
    excluded = [sku for sku in skus if sku.get("status") == "暂不整理"]
    blockers = [gap for sku in skus for gap in sku.get("gaps") or [] if gap.get("severity") == "block"]
    lines = [
        f"供应商：{batch.get('supplier_code') or ''} {batch.get('supplier_name') or ''}",
        f"批次：{batch.get('batch_no') or batch.get('batch_id') or ''}",
        f"SKU：{', '.join(sku.get('sku') or '' for sku in skus) or '待确认'}",
        f"状态：{batch.get('batch_status') or '整理中'}",
        f"阻塞项：{'；'.join(str(item.get('detail')) for item in blockers[:6]) or '无'}",
        f"缺口问题：{len(questions)} 项；人工确认：{batch.get('gate_count') or 0} 项",
    ]
    drafts.append({
        "draft_id": f"DRAFT-{_digest(batch.get('batch_id'), 'ops_notice')}",
        "kind": "ops_notice",
        "batch_id": batch.get("batch_id"),
        "recipient": "运营部-后端、资料整理群",
        "recipient_role": "employee_group",
        "roomid": "",
        "text": "\n".join(lines),
        "status": "draft_pending_human_confirmation",
        "send_policy": "发送前由员工确认；不得自动发送",
        "evidence": [],
    })
    if excluded:
        names = "、".join(sku.get("sku") or "" for sku in excluded)
        drafts.append({
            "draft_id": f"DRAFT-{_digest(batch.get('batch_id'), 'alice_notice')}",
            "kind": "alice_notice",
            "batch_id": batch.get("batch_id"),
            "recipient": "Member2bd80",
            "recipient_role": "company_employee",
            "roomid": "",
            "text": (
                f"供应商：{batch.get('supplier_code') or ''}\n"
                f"批次编号：{batch.get('batch_no') or batch.get('batch_id') or ''}\n"
                f"提供的SKU数量：{batch.get('provided_sku_count') or len(skus)}，实际整理数量：{batch.get('actual_organized_sku_count') or 0}\n"
                f"Member2bd80，有{len(excluded)}款（{names}）确认不整理了哦，不计入开发找品的数量里"
            ),
            "status": "draft_pending_human_confirmation",
            "send_policy": "必须核对具体 SKU、数量和确认依据后由员工发送",
            "evidence": [],
        })
    for change in changes:
        if change.get("field") == "价格":
            drafts.append({
                "draft_id": f"DRAFT-{_digest(batch.get('batch_id'), 'price_alert', change.get('change_id'))}",
                "kind": "price_change_alert",
                "batch_id": batch.get("batch_id"),
                "recipient": "当前用户（Memberdcc74）",
                "recipient_role": "current_user",
                "roomid": "",
                "text": (
                    f"价格变动提醒\n供应商：{change.get('supplier_code') or batch.get('supplier_code') or ''}\n"
                    f"批次：{batch.get('batch_no') or batch.get('batch_id') or ''}\n"
                    f"SKU：{change.get('sku') or '待确认'}\n"
                    f"旧价格：{change.get('old_value') if change.get('old_value') is not None else '未取得'}\n"
                    f"新价格：{change.get('new_value') if change.get('new_value') is not None else '未取得'}\n"
                    f"来源：{change.get('summary') or ''}\n"
                    f"发现时间：{change.get('detected_at') or ''}\n"
                    f"说明：价格来源或前后值不完整时只保留待确认，不自动发送。"
                ),
                "status": "draft_pending_human_confirmation",
                "send_policy": "单独提醒当前用户；发送前核对价格来源和前后值",
                "evidence": change.get("evidence") or [],
            })
        # 2026-11-06 用户明确删除「产品信息/库存变更通知待发送」：
        # 这些更新的信息供应商本来就会在群里说，数据组整理好后直接改表即可，
        # 多生成一条「通知待发送」待办纯属噪音。
        # 之前只在「变更 → gate」那条链路删过一次，这里 build_notifications()
        # 还会造 product_inventory_update 草稿、再被上层转成待办，属于漏网。
        # 整段不再生成草稿，notification_drafts 里也不会再出现。
        # 价格变动提醒（price_change_alert）保留，不属于本次删除范围。
    return drafts


def build_daily_log(batch: dict[str, Any], skus: list[dict[str, Any]], questions: list[dict[str, Any]], gates: list[dict[str, Any]]) -> dict[str, Any]:
    blocked = [gap for sku in skus for gap in sku.get("gaps") or [] if gap.get("severity") == "block"]
    current_step = 13
    for step in batch.get("steps") or []:
        if step.get("status") != "completed":
            current_step = int(step.get("seq") or 13)
            break
    return {
        "log_id": f"LOG-{_digest(batch.get('batch_id'), 'daily')}",
        "date": datetime.now(SHANGHAI).date().isoformat(),
        "owner": "Memberdcc74",
        "supplier_code": batch.get("supplier_code") or "",
        "supplier_name": batch.get("supplier_name") or "",
        "batch_no": batch.get("batch_no") or batch.get("batch_id") or "",
        "provided_sku_count": batch.get("provided_sku_count") or len(skus),
        "actual_organized_sku_count": batch.get("actual_organized_sku_count") or 0,
        "excluded_sku_count": len([sku for sku in skus if sku.get("status") == "暂不整理"]),
        "excluded_skus": [sku.get("sku") for sku in skus if sku.get("status") == "暂不整理"],
        "current_step": current_step,
        "blockers": "；".join(str(item.get("detail")) for item in blocked[:8]) or "无",
        "open_questions": len(questions),
        "pending_gates": len([gate for gate in gates if gate.get("status") == "pending"]),
        "next_step": "处理人工确认队列；补齐供应商缺口后重新运行",
        "alice_notification_status": "未触发（无确认不整理 SKU）",
        "write_status": "draft_pending_human_confirmation",
        "destination": "金山文档｜后端-工作日志（KDocs）",
        "note": "未写入金山在线表前不得标记为已填写；同日同人同批次更新同一记录",
    }


# ---------------------------------------------------------------------------
# Step execution
# ---------------------------------------------------------------------------


def _step(
    seq: int,
    *,
    status: str,
    evidence: list[str],
    gate_ids: list[str] | None = None,
    outputs: list[str] | None = None,
) -> dict[str, Any]:
    definition = STEPS[seq - 1]
    return {
        **definition,
        "status": status,
        "status_label": STEP_STATUS_LABELS.get(status, status),
        "evidence": evidence,
        "gate_ids": gate_ids or [],
        "outputs": outputs or [],
    }


def build_steps(
    batch: dict[str, Any],
    skus: list[dict[str, Any]],
    questions: list[dict[str, Any]],
    gates: list[dict[str, Any]],
    *,
    unassigned: bool = False,
    ota_written: bool,
    netdisk_access: dict[str, Any],
    manifest_count: int,
    drafts: list[dict[str, Any]],
    daily_log: dict[str, Any],
) -> list[dict[str, Any]]:
    gate_ids_by_step: dict[int, list[str]] = {}
    for gate in gates:
        gate_ids_by_step.setdefault(int(gate.get("step") or 0), []).append(gate["gate_id"])

    def gates_for(step: int) -> list[str]:
        return gate_ids_by_step.get(step, [])

    def gaps(field_prefix: str = "") -> list[dict[str, Any]]:
        result = []
        for sku in skus:
            for gap in sku.get("gaps") or []:
                if not field_prefix or str(gap.get("field") or "").startswith(field_prefix) or str(gap.get("rule") or "").startswith(field_prefix):
                    result.append(gap)
        return result

    step1_gaps = []
    has_skus = bool(skus)
    if not batch.get("supplier_name"):
        step1_gaps.append("供应商中文全称未取得")
    if not batch.get("supplier_code"):
        step1_gaps.append("供应商代码未取得")
    if not batch.get("fields", {}).get("payment_account"):
        step1_gaps.append("收款账号未取得/未核对")
    if not batch.get("fields", {}).get("cooperation"):
        step1_gaps.append("合作/收款/发货状态未确认")
    steps = [
        _step(1, status="action_required" if step1_gaps or unassigned else "completed", evidence=step1_gaps or ["供应商基础资料已提取"], gate_ids=gates_for(1), outputs=["供应商资料卡", "证据索引"]),
        _step(2, status="action_required" if unassigned else ("completed" if batch.get("roomid") and skus else "blocked"), evidence=[f"批次 {batch.get('batch_id')}；群聊 {batch.get('roomid') or '未定位'}；SKU {len(skus)} 个"], gate_ids=gates_for(2), outputs=["整理任务队列", "分组索引"]),
        _step(3, status="blocked" if unassigned or not has_skus else ("action_required" if any(g.get("rule") in {"dimension_consistency", "weight_logic"} for g in gaps()) else "completed"), evidence=[g.get("detail") for g in gaps() if g.get("rule") in {"dimension_consistency", "weight_logic"}][:6] or (["尺寸/重量检查通过"] if has_skus else ["无 SKU，无法检查"]), gate_ids=gates_for(3), outputs=["标准化规格表"]),
        _step(4, status="blocked" if unassigned or not has_skus else ("action_required" if any(str(g.get("rule") or "").startswith("stock") for g in gaps()) else "completed"), evidence=[g.get("detail") for g in gaps() if str(g.get("rule") or "").startswith("stock")][:6] or (["库存检查通过"] if has_skus else ["无 SKU，无法检查"]), gate_ids=gates_for(4), outputs=["库存判定", "补货分支结果"]),
        _step(5, status="action_required" if unassigned else ("completed" if batch.get("roomid") and batch.get("supplier_code") else ("action_required" if batch.get("roomid") else "blocked")), evidence=[f"群聊 {batch.get('roomid') or '未定位'}；" + "；".join(batch.get("group_evidence") or [])], gate_ids=gates_for(5), outputs=["群组核验", "群消息草稿"]),
        _step(6, status="blocked" if unassigned or not has_skus or not ota_written else "action_required", evidence=[("待归属批次，不生成 Ota 行" if unassigned else f"Ota 草稿行数 {len(skus)}；字段级校验 {sum(len(sku.get('gaps') or []) for sku in skus)} 项")], gate_ids=gates_for(6), outputs=["Ota 草稿", "字段级校验报告"]),
        _step(7, status="blocked" if unassigned or not has_skus else ("action_required" if any(str(g.get("rule") or "").startswith(("image_", "required_images", "dimension_image", "manual", "certification")) for g in gaps()) else "completed"), evidence=[g.get("detail") for g in gaps() if str(g.get("rule") or "").startswith(("image_", "required_images", "dimension_image", "manual", "certification"))][:6] or (["图片/文件检查通过"] if has_skus else ["无 SKU，无法检查"]), gate_ids=gates_for(7), outputs=["文件合规报告", "缺失/疑似错配清单"]),
        _step(8, status="blocked" if unassigned or not has_skus else ("action_required" if questions else "completed"), evidence=[f"生成 {len(questions)} 条供应商问题草稿" if questions else ("无供应商缺口" if has_skus else "无 SKU，无法生成追问")], gate_ids=gates_for(8), outputs=["供应商问题草稿", "回复关联结果"]),
        _step(9, status="blocked" if unassigned or not has_skus else ("action_required" if any(g.get("rule") == "product_link" and g.get("status") != "pass" for g in gaps()) else "completed"), evidence=[g.get("detail") for g in gaps() if g.get("rule") == "product_link"][:4] or (["产品链接检查通过；认证/说明书适用性见步骤 7"] if has_skus else ["无 SKU，无法检查"]), gate_ids=gates_for(9), outputs=["链接检查报告", "认证/说明书索引"]),
        _step(10, status="blocked" if unassigned or not has_skus else ("action_required" if any(g.get("rule", "").startswith("price") for g in gaps()) or any(change.get("field") == "价格" for change in batch.get("changes") or []) else "completed"), evidence=[g.get("detail") for g in gaps() if str(g.get("rule") or "").startswith("price")][:6] or (["价格检查通过"] if has_skus else ["无 SKU，无法计算"]), gate_ids=gates_for(10), outputs=["平台价格库存快照", "计算证据"]),
        _step(11, status="blocked" if unassigned or not has_skus or not netdisk_access.get("accessible") else "action_required", evidence=[f"上传清单 {manifest_count} 个文件；网盘 {'可访问' if netdisk_access.get('accessible') else netdisk_access.get('error') or '不可访问'}"], gate_ids=gates_for(11), outputs=["上传清单", "版本/哈希报告"]),
        _step(12, status="blocked" if unassigned or not has_skus else ("action_required" if drafts else "completed"), evidence=[f"通知草稿 {len(drafts)} 份；全部待人工确认" if drafts else ("无需通知" if has_skus else "无 SKU，无法生成通知")], gate_ids=gates_for(12), outputs=["运营通知草稿", "变更/价格提醒草稿"]),
        _step(13, status="action_required", evidence=[f"日志草稿 {daily_log.get('log_id')}；目标 {daily_log.get('destination')}"], gate_ids=gates_for(13), outputs=["每日后端进度日志草稿", "新品对接确认表草稿"]),
    ]
    return steps


# ---------------------------------------------------------------------------
# Main run
# ---------------------------------------------------------------------------


def _load_previous_snapshots(settings: Settings) -> dict[str, dict[str, Any]]:
    conn = connect(settings.db_path)
    ensure_sop_schema(conn)
    result: dict[str, dict[str, Any]] = {}
    for row in conn.execute("SELECT snapshot_key, captured_at, payload_json FROM sop_snapshots"):
        try:
            result[row["snapshot_key"]] = {"captured_at": row["captured_at"], "payload": json.loads(row["payload_json"])}
        except json.JSONDecodeError:
            continue
    conn.close()
    return result


def _snapshot_payload(sku: dict[str, Any]) -> dict[str, Any]:
    fields = sku.get("fields") or {}
    keys = (
        "supplier_name", "stock", "pickup_ddp_price", "dropship_price", "net_weight",
        "gross_weight", "product_dimensions", "package_dimensions", "product_color",
        "packaging_language", "certifications", "product_link", "manual_path",
        "shipping_method", "category", "region", "platform",
    )
    return {key: fields.get(key) for key in keys if not _is_empty(fields.get(key))}


def _snapshot_changes(
    previous: dict[str, dict[str, Any]],
    sku: dict[str, Any],
    batch: dict[str, Any],
) -> list[dict[str, Any]]:
    key = sku.get("task_id") or f"{batch.get('batch_id')}::{sku.get('sku')}"
    old = (previous.get(key) or {}).get("payload") or {}
    current = _snapshot_payload(sku)
    changes: list[dict[str, Any]] = []
    for field, new_value in current.items():
        if field not in old or _is_empty(old.get(field)):
            continue
        old_value = old.get(field)
        if _display(old_value) == _display(new_value):
            continue
        changes.append({
            "change_id": f"CHG-{_digest(key, field, old_value, new_value)}",
            "batch_id": batch.get("batch_id"),
            "supplier_code": batch.get("supplier_code") or "",
            "sku": sku.get("sku") or "",
            "field": FIELD_LABELS.get(field, field),
            "old_value": old_value,
            "new_value": new_value,
            "summary": f"{FIELD_LABELS.get(field, field)} 由 {_display(old_value)} 变为 {_display(new_value)}",
            "source": "snapshot_compare",
            "detected_at": now_iso(),
            "already_notified": False,
            "status": "pending_confirmation",
            "evidence": [],
        })
    return changes


def _dedupe_changes(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str]] = set()
    result: list[dict[str, Any]] = []
    for change in changes:
        key = (
            str(change.get("sku") or ""),
            str(change.get("field") or ""),
            _display(change.get("new_value"))[:80] + "|" + str(change.get("summary") or "")[:80],
        )
        if key in seen:
            continue
        seen.add(key)
        change["change_id"] = f"CHG-{len(result)+1:03d}"
        result.append(change)
    return result


_NETDISK_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _netdisk_access_cached(root: str, ttl: float = 300.0) -> dict[str, Any]:
    """网盘可达性带缓存：同一个 root 在 TTL 内只真正检测一次。

    云端服务器连不到公司内网的 SMB 共享，每次检测都要等满 timeout（5 秒）。
    而 SOP 构建是按批次循环的，37 个批次各测一次就是 3 分钟纯等待。
    """
    import time as _time

    hit = _NETDISK_CACHE.get(root)
    if hit and _time.time() - hit[0] < ttl:
        return hit[1]
    result = check_access(root)
    _NETDISK_CACHE[root] = (_time.time(), result)
    return result


def build_sop_run(
    settings: Settings,
    classification: dict[str, Any] | None = None,
    progress: Any = None,
) -> dict[str, Any]:
    def _note(stage: str, text: str) -> None:
        if progress is None:
            return
        try:
            progress(stage, text)
        except Exception:
            pass

    classification = classification or build_conversations(settings)
    conversations = classification.get("conversations") or []
    messages = flatten_messages(classification)
    directory = load_supplier_directory(settings)
    previous = _load_previous_snapshots(settings)
    batches_raw = build_batches(classification, messages, directory)
    # 统一过滤：内部群的历史批次（7 天前）在这里彻底剔除，之后不再生成任何
    # 待办/验收项。之前只过滤了 detect_batch_assignments 的返回，但 build_batches
    # 的 unassigned 分支会再追加一批，导致内部群的老批次重新冒出来、污染待办和验收台。
    import time as _time
    _now = _time.time()
    _kept_raw = []
    for _b in batches_raw:
        if not _b.get("internal_group"):
            _kept_raw.append(_b)
            continue
        _mid = str(_b.get("source_msgid") or "")
        _mt = re.search(r"_(\d{13})", _mid)
        _ts = int(_mt.group(1)) / 1000 if _mt else 0.0
        if _now - _ts <= 7 * 86400:
            _kept_raw.append(_b)
    batches_raw = _kept_raw
    # 给每个批次划定时间窗口：本批声明时间 → 同群下一批声明时间。
    # 老供应商在旧群里再来新货时，必须只取新货那段时间的消息，
    # 否则尺寸/库存会被上一个批次抢走（实测三个批次库存全变成 100）。
    _assign_batch_windows(batches_raw, messages)
    link_cache: dict[str, bool | None] = {}
    all_gates: list[dict[str, Any]] = []
    all_questions: list[dict[str, Any]] = []
    all_drafts: list[dict[str, Any]] = []
    all_changes: list[dict[str, Any]] = []
    all_auto_updates: list[dict[str, Any]] = []
    all_skus: list[dict[str, Any]] = []
    batch_results: list[dict[str, Any]] = []
    from .team_store import Store
    stock_store = Store(settings.data_home / "data" / "team.db")
    blocked_reviews = []

    # 一次运行内共用同一份缓存：变更匹配与证据判断都命中它就零模型调用。
    from . import ai_cache as _ai_cache

    _ai_cache_path = settings.reports_dir / "ai_cache.json"
    _run_cache = _ai_cache.load(_ai_cache_path)

    _batch_total = len(batches_raw)
    for _batch_index, raw_batch in enumerate(batches_raw, 1):
        _note("ai", f"正在整理第 {_batch_index}/{_batch_total} 个批次")
        batch = dict(raw_batch)
        batch_id = str(batch.get("batch_id") or "").strip()
        stock_review = stock_store.zero_stock_batch(batch_id)
        if stock_review and stock_review["decision"] == "no_plan":
            blocked_reviews.append(stock_review)
            continue
        batch_messages = _batch_messages(batch, conversations, messages)
        batch_skus = [str(sku) for sku in batch.get("skus") or []]
        if not batch_skus and str(batch.get("roomid") or "").strip():
            # 正文没点型号时，从该群最近的 Excel 兜底取（发货情况表的「产品SKU」列）。
            # 2026-11-12 用户要求：SKU 清单能从群里拿到就不要生成待办让人填。
            try:
                from .sop_extract import skus_from_group_excel

                batch_skus = skus_from_group_excel(
                    settings.db_path,
                    str(batch.get("roomid") or ""),
                    settings.media_dir,
                )
                if batch_skus:
                    batch["skus"] = list(batch_skus)
                    _note("ai", f"{batch.get('batch_id')}: 从群内 Excel 补全 {len(batch_skus)} 个 SKU")
            except Exception as exc:  # noqa: BLE001
                _note("ai", f"{batch.get('batch_id')}: 群内 Excel 取 SKU 失败 {str(exc)[:60]}")

        def _ev(skus: list[str] | None = None, keywords: list[str] | None = None, limit: int = 5) -> list[dict[str, Any]]:
            """Evidence for one audit item: its SKUs/field keywords, not the whole batch."""
            return _evidence_for(
                batch_messages,
                skus if skus is not None else batch_skus,
                keywords,
                limit,
            )

        fields, field_evidence = extract_fields(batch_messages, batch_skus)
        # Batch assignment notes are evidence too.
        notes = "\n".join(batch.get("notes") or [])
        if re.search(r"不含中文|全英文", notes) and not fields.get("packaging_language"):
            match = re.search(r"[^\n。；;]{0,20}(?:不含中文|全英文包装|英文包装)[^\n。；;]{0,30}", notes)
            if match:
                fields["packaging_language"] = match.group(0).strip()
        if re.search(r"库存.*未回复|库存.*更新", notes) and "stock" not in fields:
            fields["stock_note"] = "批次备注：最新库存供应商暂未回复/后续更新"
        if re.search(r"预估|实报", notes):
            fields["dropship_is_estimate"] = True
        # A field found only in an employee question is not a supplier answer.
        # Batch notes written by the operator are still valid evidence.
        for key, note_pattern in {
            "packaging_language": r"不含中文|全英文|中文包装|包装语言",
            "shipping_method": r"自提|一件代发|FedEx|UPS|物流|快递",
        }.items():
            evidence_items = field_evidence.get(key) or []
            if fields.get(key) and evidence_items and evidence_items[0].get("role") != "supplier":
                if not re.search(note_pattern, notes, re.IGNORECASE):
                    fields.pop(key, None)
                    field_evidence.pop(key, None)

        supplier_name = _supplier_name_for(batch, fields, directory)
        batch["supplier_name"] = supplier_name
        batch["category"] = str(batch.get("category") or fields.get("category") or "").strip()
        batch["region"] = str(fields.get("region") or ("US" if "Doba" in str(fields.get("platform") or "") else "")).strip()
        batch["platform"] = str(fields.get("platform") or "").strip()
        batch["priority"], batch["priority_note"] = _infer_priority(batch_messages)
        batch["data_cutoff"] = _max_time(batch_messages) or batch.get("source_time")
        batch["fields"] = fields
        batch["field_evidence"] = field_evidence
        batch["messages"] = [
            {
                "msgid": message.get("source_msgid"),
                "time": message.get("time"),
                "sender": (message.get("sender") or {}).get("name"),
                "role": (message.get("sender") or {}).get("role"),
                "text": normalize_text(message.get("text") or "")[:500],
                "conversation": message.get("_display_name"),
                "media_count": len(message.get("media") or []),
            }
            for message in batch_messages[-30:]
        ]

        import os as _os, time as _time
        _dbg = _os.getenv("AGENT_DEBUG") == "1"
        _tb = _time.time()

        def _mark(label: str) -> None:
            if _dbg:
                import sys as _sys
                print(f"[sop {_time.time() - _tb:6.1f}s] {batch.get('batch_id')} {label}", file=_sys.stderr, flush=True)

        _mark("批次开始")

        # 开发在群里直接发的原始包：.et 表格、整包 zip/rar。
        # 这些不属于任何 SKU，上传网盘时单独进
        # \\192.0.2.42\示例企业\AI\开发原始文件\，和整理后的 SKU 资料分开存。
        raw_files: list[str] = []
        for message in batch_messages:
            role = str((message.get("sender") or {}).get("role") or "")
            if role == "supplier":
                continue
            for media in message.get("media") or []:
                path = str(media.get("file_path") or "")
                low = path.lower()
                if not path:
                    continue
                if low.endswith((".et", ".ett", ".zip", ".rar", ".7z")):
                    if path not in raw_files:
                        raw_files.append(path)
        batch["raw_files"] = raw_files
        _mark(f"开发原始件 {len(raw_files)} 个")

        # Excel attachments in the batch.
        excel_rows: list[dict[str, Any]] = []
        excel_reports: list[dict[str, Any]] = []
        for message in batch_messages:
            for media in message.get("media") or []:
                path = str(media.get("file_path") or "")
                if path.lower().endswith((".xlsx", ".xlsm", ".xls")):
                    report = parse_excel_file(path)
                    report["sender"] = (message.get("sender") or {}).get("name") or ""
                    report["time"] = message.get("time")
                    excel_reports.append(report)
                    excel_rows.extend(report.get("rows") or [])
        batch["excel_reports"] = excel_reports
        _mark(f"Excel 解析完成 rows={len(excel_rows)}")
        sku_records: list[dict[str, Any]] = []
        sku_inputs = []
        for sku in batch_skus:
            excel_row = _sku_from_excel(excel_rows, sku)
            # 批次级兜底过滤：供应商只报了 N01 的尺寸时，批次级提取会拿到
            # N01 的值；如果不加过滤，N02 也会套上一模一样的尺寸（用户在
            # 六表待写入里看到 N02=480x160x500 就是这个原因）。
            # 规则：某字段的来源消息点名了别的 SKU 且没点名当前 SKU → 剔除。
            filtered_fields = dict(fields)
            # 证据在独立的 field_evidence 里（fields 本身没有 _evidence 键）
            for key, evs in (field_evidence or {}).items():
                if key.startswith("_") or key not in filtered_fields:
                    continue
                for e in evs or []:
                    text = str(e.get("text") or "").lower()
                    other_hit = any(
                        o != sku and any(a.lower() in text for a in _sku_aliases(o))
                        for o in batch_skus if o != sku
                    )
                    self_hit = any(a.lower() in text for a in _sku_aliases(sku))
                    if other_hit and not self_hit:
                        filtered_fields.pop(key, None)
                        break
            sku_fields, origin = _merge_sku_fields(filtered_fields, excel_row)
            # 多 SKU 批次必须按 SKU 各自提取：供应商常写成
            # 「PMZV-J45 尺寸 520x173x555，净重 2.83LB」「PMZV-J46 尺寸 480x160x500…」
            # 如果只用批次级结果，三个 SKU 会共用同一个尺寸重量。
            # 这里挑出提到该 SKU 的消息，并把句子里属于别的 SKU 的片段剔掉，
            # 再单独提取，覆盖批次级的值。
            # 消息归属：提到某 SKU 的消息归它；没提 SKU 的消息（如单独的「库存 800」）
            # 归给「时间上最近提到过的 SKU」。供应商习惯先报型号再补库存，
            # 严格只认「提到该 SKU 的消息」会让后补的库存丢给别的 SKU。
            sku_msgs = []
            if batch_messages and "_sku_context" not in batch_messages[0]:
                _tag_sku_context(batch_messages, batch_skus)
            aliases = [a.lower() for a in _sku_aliases(sku)]
            for m in batch_messages:
                text = str(m.get("text") or "")
                low = text.lower()
                ctx = str(m.get("_sku_context") or "")
                hit = any(a in low for a in aliases)
                if not hit and ctx.upper() != sku.upper():
                    continue
                sliced = dict(m)
                sliced["text"] = _slice_text_for_sku(text, sku, batch_skus)
                sku_msgs.append(sliced)
            if sku_msgs:
                specific, specific_ev = extract_fields(sku_msgs, [sku])
                for key, value in specific.items():
                    if key.startswith("_"):
                        continue
                    if value in (None, "", []):
                        continue
                    sku_fields[key] = value
                    origin[key] = "sku_message"
                for key, ev in specific_ev.items():
                    if ev:
                        sku_fields.setdefault("_evidence", {})[key] = ev
            sku_fields["_origin"] = origin
            sku_fields["_evidence"] = field_evidence
            if excel_row:
                sku_fields["_excel_row"] = {key: value for key, value in excel_row.items() if not key.startswith("_")}
            sku_inputs.append((sku, sku_fields))

        zero_skus = [sku for sku, data in sku_inputs if to_float(data.get("stock")) == 0]
        if not sku_inputs and to_float(fields.get("stock")) == 0:
            zero_skus = ["批次库存"]
        if zero_skus and batch_id:
            stock_review = stock_store.register_zero_stock(batch_id, zero_skus)
        if stock_review:
            batch["zero_stock_decision"] = stock_review["decision"]
            if stock_review["decision"] != "has_plan":
                blocked_reviews.append(stock_review)
                continue

        for sku, sku_fields in sku_inputs:
            media = inspect_media(batch_messages, sku=sku)
            # Keep Excel files as media findings for the file compliance report.
            for report in excel_reports:
                media.append({
                    "file_name": report.get("file_name"),
                    "file_path": report.get("file"),
                    "media_type": "file",
                    "category": "excel",
                    "checks": [{
                        "rule": "excel_parse", "label": "Excel 可解析",
                        "status": "pass" if not report.get("error") else "review",
                        "severity": "block",
                        "detail": report.get("error") or f"{len(report.get('rows') or [])} 行可识别",
                    }],
                    "sender": report.get("sender") or "",
                    "sender_role": "supplier",
                    "time": report.get("time"),
                })
            sku_record = build_sku_record(batch, sku, batch_messages, sku_fields, media, link_cache, batch_skus=batch_skus)
            sku_records.append(sku_record)
            all_skus.append(sku_record)

        _mark(f"SKU 明细完成 count={len(sku_records)}")
        questions = [] if batch.get("unassigned") else build_questions(batch, sku_records)
        _mark("缺口问题完成")
        all_questions.extend(questions)

        # Netdisk access / manifest.
        # 网盘可达性一轮只测一次：云端连不到内网共享，每次检测都要等满 5 秒超时，
        # 37 个批次重复测就是三分钟纯等待（曾经把自算卡到 5 分钟跑不完）。
        netdisk_root = "\\\\192.0.2.42\\示例企业"
        if _os.getenv("AGENT_SKIP_NETDISK") == "1":
            # 云端服务器不在公司内网，访问 \\192.0.2.42 必然超时。
            # 这里直接给出「不可访问」结论，省掉每批 5 秒的等待。
            netdisk_access = {
                "root": netdisk_root,
                "accessible": False,
                "entries": [],
                "error": "云端无内网访问，已跳过检测（归档由本机执行器完成）",
                "checked_at": now_iso(),
            }
        else:
            netdisk_access = _netdisk_access_cached(netdisk_root)
        batch["netdisk_access"] = netdisk_access
        _mark("网盘检查完成")
        # Manifest is built from supplier-sent files; employee screenshots are
        # kept as reference but not uploaded as supplier material.
        manifest = build_manifest(
            {"batches": [{**batch, "skus": sku_records}]},
            netdisk_root,
            staging_dir=settings.reports_dir / "naming_staging",
        )
        batch["manifest"] = manifest
        _mark(f"清单生成完成 files={len(manifest)}")
        naming_issues = [
            issue
            for sku_record in sku_records
            for issue in (sku_record.get("naming") or {}).get("issues") or []
        ]
        batch["naming_issues"] = naming_issues

        # Changes: observed messages + snapshot comparison.
        observed = detect_changes(batch_messages, directory)
        snapshot = []
        for sku_record in sku_records:
            snapshot.extend(_snapshot_changes(previous, sku_record, batch))
        changes = _dedupe_changes(observed + snapshot)
        for change in changes:
            change.setdefault("batch_id", batch.get("batch_id"))

        # Auto-apply detected changes: the operator asked for no confirmation
        # step here, only an audit trail.
        try:
            from .auto_update import apply_changes
            from .llm_proxy import ProxyClient

            # 无 AI 模式（云端自算默认走这个）：不创建客户端。
            # 否则每个批次都会调一次模型，每次几十秒，37 批就是十几分钟——
            # 自算会卡在 activating 一直跑不完。
            _auto_client = (
                None
                if _os.getenv("AGENT_NO_AI_EVIDENCE") == "1"
                else ProxyClient.from_settings(settings)
            )
            if _auto_client and changes:
                _applied = apply_changes(
                    sku_records, changes, _auto_client,
                    batch_id=str(batch.get("batch_id") or ""),
                    cache=_run_cache,
                )
                batch["auto_updates"] = _applied
                all_auto_updates.extend(_applied)
        except Exception:
            pass
            change.setdefault("supplier_code", batch.get("supplier_code") or "")
        all_changes.extend(changes)
        batch["changes"] = changes

        # Gates.
        gates: list[dict[str, Any]] = []
        if not batch.get("supplier_name"):
            gates.append(make_gate(batch=batch, step=1, kind="business", title="供应商中文全称待确认", detail="未从会话中取得供应商完整中文名称", evidence=_ev(keywords=["有限公司", "公司", "供应商"])))
        if not fields.get("payment_account"):
            gates.append(make_gate(batch=batch, step=1, kind="business", title="收款账号待核对", detail="未发现银行信息 PDF 或明确的收款账号消息。此信息通常由开发对接时私聊取得；若开发无法提供，请转数据组，由数据在群里向供应商追问。**（整理资料注意事项：未提供有效收款账户的供应商，驳回资料整理，不要对接给运营上架）**", evidence=_ev(keywords=["账号", "银行", "开户", "收款"])))
        else:
            gates.append(make_gate(batch=batch, step=1, kind="business", title="收款账号需人工核对", detail="已找到银行信息附件/消息；账号有效性、户名和币种需人工核对", evidence=(fields.get("payment_account") or {}).get("messages") or []))
        if not fields.get("cooperation"):
            gates.append(make_gate(batch=batch, step=1, kind="business", title="合作/收款/发货状态待确认", detail="未取得开发或供应商对合作流程、收款、发货的明确确认。此信息通常由开发对接时私聊取得；若开发无法提供，请转数据组，由数据在群里向供应商追问。", evidence=_ev(keywords=["合作", "发货", "收款", "开发"])))
        if not batch.get("roomid"):
            gates.append(make_gate(batch=batch, step=2, kind="unknown", title="供应商群待确认", detail="未定位到包含该供应商成员的群聊；不能自动发送供应商问题", evidence=_ev(keywords=["群", "供应商", batch.get("supplier_name") or ""])))
        # 「SKU 清单待确认」待办已删除（2026-11-12 用户要求）：
        # SKU 在群里的 Excel/消息里能拿到，取不到就留空继续走，不再让人手工填。
        # 只有欧洲才需要确认具体国家（欧盟各国税费不同，要单独核算）；
        # 走哪个平台不用问，物流费在第一步也不用确认。这是 2026-11-05 定的口径。
        if str(batch.get("region") or "").strip().upper() == "EU":
            gates.append(make_gate(
                batch=batch, step=2, kind="business",
                title="发往欧洲哪个国家待确认",
                detail="这批货发往欧洲，需确认具体国家——欧盟各国税费不同，要单独核算。",
                evidence=_ev(keywords=["欧洲", "德国", "法国", "英国", "意大利", "西班牙", "葡萄牙"]),
            ))
        # Dimension / weight / stock gates are grouped by rule so two SKUs
        # with the same missing field produce one actionable item.
        rule_groups: dict[str, dict[str, Any]] = {}
        for sku_record in sku_records:
            for gap in sku_record.get("gaps") or []:
                rule = str(gap.get("rule") or "")
                if rule in {"dimension_consistency", "weight_logic"} and gap.get("status") in {"fail", "review", "missing"}:
                    key = rule
                    step = 3
                    # 标题跟着判定走：只有产品尺寸时该说「包装尺寸待确认」，
                    # 统称「尺寸待确认」会让人以为一个字都没提到。
                    title = str(gap.get("label") or "") if gap.get("status") == "missing" else (
                        "尺寸待确认" if rule == "dimension_consistency" else "重量待确认")
                    if not title:
                        title = "尺寸待确认" if rule == "dimension_consistency" else "重量待确认"
                elif rule.startswith("stock") and gap.get("status") in {"missing", "review", "exclude"}:
                    key = "stock"
                    step = 4
                    # 标题必须跟判定结论走：库存低但还没补货计划时是「问供应商」，
                    # 只有补货也不足才是「问运营」。标题写死成「待运营确认」会把
                    # 该问供应商的活派给运营（关键词「运营确认」会抢先命中）。
                    _ask = str(gap.get("ask_role") or "")
                    if gap.get("status") == "missing" or _ask == "supplier":
                        title = "库存/补货待供应商补充"
                    else:
                        title = "库存/补货待运营确认"
                else:
                    continue
                group = rule_groups.setdefault(key, {"step": step, "title": title, "skus": [], "details": [], "evidence": []})
                if sku_record.get("sku") not in group["skus"]:
                    group["skus"].append(sku_record.get("sku"))
                if gap.get("detail") and gap.get("detail") not in group["details"]:
                    group["details"].append(gap.get("detail"))
                group["evidence"].extend(gap.get("evidence") or [])
        # 2026-11-12：SKU 级缺口里，**只有「需要运营拍板」的**才生成待办
        # （库存 <50 补货不足、物流受限这类）；尺寸/净重毛重/库存缺失这种 AI 能从群里
        # Excel 拿到的，不进待办，只体现在「复制全部追问」里。
        for key, group in rule_groups.items():
            if "运营确认" not in str(group.get("title") or ""):
                continue
            sku_text = "、".join(str(s) for s in group["skus"] if s) or "待确认"
            detail_text = "；".join(str(item) for item in group["details"][:4])
            # 把具体 SKU 写进正文，员工一眼就知道是哪个，不用再去翻证据
            # 整理资料注意事项 26.10.26：需要运营确认是否整理的产品，
            # 必须带齐「供应商编号、批次、产品图、SKU、价格、库存」六项。
            _code = str(batch.get("supplier_code") or "待确认")
            _bid = str(batch.get("batch_id") or "")
            _fields = batch.get("fields") or {}
            _ddp = _fields.get("ddp_price") or _fields.get("ddp") or "待补"
            _ship = _fields.get("dropship_price") or _fields.get("dropship") or "待补"
            _stock_n = ""
            for _sku_rec in sku_records:
                if str(_sku_rec.get("sku") or "") in [str(s) for s in group["skus"]]:
                    _stock_n = str((_sku_rec.get("fields") or {}).get("stock") or "")
                    break
            _img_n = sum(
                1 for _m in (batch.get("media") or [])
                if str(_m.get("category") or "") == "image"
            )
            _six = (
                f"供应商编号：{_code}｜批次：{_bid}｜SKU：{sku_text}"
                f"｜价格：DDP {_ddp} / 一件代发 {_ship}"
                f"｜库存：{_stock_n or '见供应商最新回复'}｜产品图：{_img_n} 张（见资料面板）"
            )
            detail_text = _six + "。" + (detail_text if detail_text else "需运营判断是否继续整理")
            gates.append(make_gate(
                batch=batch, step=group["step"], kind="business",
                title=f"{group['title']}（{sku_text}）",
                detail=detail_text,
                evidence=group["evidence"][:5] or _ev(skus=group["skus"], keywords=[group["title"]]),
                sku=group["skus"][0] if len(group["skus"]) == 1 else "",
            ))
        # 「供应商群资料请求待发送」待办已删除（2026-11-13 用户要求）：
        # 追问的修改/复制在「批次快捷操作」里已有（修改全部追问 / 复制全部追问），
        # 这里不再单独生成一张待办卡。
        _ = questions
        if sku_records:
            # 原先这里是「Ota 草稿待核对并写入金山在线表」，只管六表里的第一张。
            # 现在改为一张待办覆盖全部六张表，并把「具体要写什么」的预览直接放进 detail，
            # 员工点开就能核对，不用另外去查。
            from .kdocs_writer import preview_text

            _today = datetime.now().strftime("%Y/%m/%d")
            # 「填写金山在线六表」待办已删除（2026-11-12 用户：表格功能没做好，先不做）
            _ = preview_text  # 保留引用避免 import 报未使用
            _ = _today
        media_groups: dict[str, dict[str, Any]] = {}
        for sku_record in sku_records:
            for gap in sku_record.get("gaps") or []:
                rule = str(gap.get("rule") or "")
                if rule.startswith(("image_", "required_images", "dimension_image")):
                    category = "image"
                elif rule.startswith("manual"):
                    category = "manual"
                elif rule.startswith("certification"):
                    category = "certification"
                else:
                    continue
                group = media_groups.setdefault(category, {"skus": [], "details": [], "evidence": []})
                if sku_record.get("sku") not in group["skus"]:
                    group["skus"].append(sku_record.get("sku"))
                if gap.get("detail") and gap.get("detail") not in group["details"]:
                    group["details"].append(gap.get("detail"))
                group["evidence"].extend(gap.get("evidence") or [])
        labels = {"image": "图片合规", "manual": "说明书", "certification": "认证"}
        for category, group in media_groups.items():
            sku_text = "、".join(str(s) for s in group["skus"] if s) or "待确认"
            detail_text = "；".join(str(item) for item in group["details"][:5])
            detail_text = f"涉及 SKU：{sku_text}。" + (detail_text if detail_text else "相关文件缺失或不达标")
            gates.append(make_gate(
                batch=batch,
                step=7,
                kind="business",
                title=f"{labels[category]}待确认（{sku_text}）",
                detail=detail_text,
                evidence=group["evidence"][:5] or _ev(skus=group["skus"], keywords=[labels[category], "图片", "说明书", "认证"]),
                sku=group["skus"][0] if len(group["skus"]) == 1 else "",
            ))
        # 物流指定分级（整理资料注意事项 26.10.26）：
        # 都不能指定 → 要问运营是否继续整理；只能其一 → 通知运营时备注。
        try:
            from .sop_rules import shipping_limit_level

            _ship_text = " ".join(
                str(m.get("text") or "") for m in (batch_messages or [])[:200]
            )
            _level = shipping_limit_level(_ship_text)
            if _level == "none":
                gates.append(make_gate(
                    batch=batch, step=8, kind="business",
                    title="物流无法指定 UPS/FedEx，需问运营是否整理",
                    detail="供应商明确表示自提/一件代发都不能指定 UPS 或 FedEx。按规则：需询问运营该批次是否继续整理。",
                    evidence=_ev(keywords=["UPS", "FedEx", "指定", "物流"]),
                ))
            elif _level == "one":
                gates.append(make_gate(
                    batch=batch, step=8, kind="business",
                    title="物流只能指定一种快递，通知运营时需备注",
                    detail="供应商表示 UPS / FedEx 只能指定其中一个。按规则：通知运营时要在备注里写明，并在奥塔表备注。",
                    evidence=_ev(keywords=["UPS", "FedEx", "只能", "指定"]),
                ))
        except Exception:
            pass

        if naming_issues:
            gates.append(make_gate(
                batch=batch,
                step=7,
                kind="business",
                title="命名/归档规则待确认",
                detail="；".join(str(item) for item in naming_issues[:8]),
                evidence=[],
            ))
        if questions:
            # 草稿全文写进 detail：员工在「立即办理」里直接看到要发什么，复制或改后发送
            draft_lines = []
            for question in questions:
                label = str(question.get("field_label") or question.get("field") or "")
                body = str(question.get("question") or "").strip()
                if body:
                    draft_lines.append(f"【{label}】{body}" if label else body)
            draft_text = "\n\n".join(draft_lines)[:2000]
            # 「供应商追问待发送」待办已删除（2026-11-12 用户：批次快捷操作里已有复制全部追问）
            _ = draft_text
        for sku_record in sku_records:
            for gap in sku_record.get("gaps") or []:
                if gap.get("rule") == "product_link" and gap.get("status") != "pass":
                    gates.append(make_gate(batch=batch, step=9, kind="business", title=f"{sku_record.get('sku')} 产品链接待确认", detail=gap.get("detail") or "", evidence=gap.get("evidence") or [], sku=sku_record.get("sku") or ""))
        if sku_records:
            gates.append(make_gate(batch=batch, step=10, kind="financial", title="价格/费用待财务确认", detail="DDP、一件代发、税费和物流估算为候选值；最终价格需业务/财务确认", evidence=_ev(keywords=["价格", "DDP", "运费", "报价", "自提"])))
        # 「XX 价格变动提醒待确认」待办已删除（2026-11-13 用户要求：所有批次都不要这个功能）
        _ = changes
        if sku_records:
            # 第 11 步（网盘上传）是 AI 自动环节：执行器直接归档到 AI归档，
            # 结果在「AI 自动化」窗口展示，**不进待办**（2026-11-11 用户明确）。
            # 这里只保留运行记录所需的清单，不生成 gate。
            batch["netdisk_manifest_size"] = len(manifest)
            # 网盘不可访问时不再生成「网盘权限未开通」待办（2026-11-05 用户要求删除）：
            # 云端本来就进不了内网，这条每次都会冒出来刷屏，实际由内网执行器完成上传。
            # 只留运行日志，让界面干净。
        excluded = [sku for sku in sku_records if sku.get("status") == "暂不整理"]
        batch["skus"] = sku_records
        batch["questions"] = questions
        batch["gates"] = gates
        batch["gate_count"] = len(gates)
        batch["excluded_skus"] = [sku.get("sku") for sku in excluded]
        batch["actual_organized_sku_count"] = len([sku for sku in sku_records if sku.get("status") == "可上传"])
        batch["batch_status"] = "待确认" if not sku_records else ("可上传" if all(sku.get("status") == "可上传" for sku in sku_records) else "整理中")

        drafts = [] if batch.get("unassigned") else build_notifications(batch, sku_records, questions, changes)
        all_drafts.extend(drafts)
        for draft in drafts:
            if not sku_records or draft.get("status") == "already_notified":
                continue
            step = 12
            # 「通知草稿待发送」和「价格变更提醒待发送」都已删除
            # （2026-11-12 / 2026-11-13 用户要求），这两类草稿一律不生成待办
            if str(draft.get("kind")) in ("ops_notice", "price_change_alert"):
                continue
            # 草稿类待办统一命名，别把内部 kind 名（ops_notice）直接露给员工看
            kind_label = {
                "ops_notice": "通知草稿待发送",
                "price_change_alert": "价格变更提醒待发送",
            }.get(str(draft.get("kind")), f"{draft.get('kind')} 待发送")
            gates.append(make_gate(batch=batch, step=step, kind="send", title=kind_label, detail=f"以下为拟发送的通知草稿（发送前需确认）：\n\n" + str(draft.get("text") or "")[:1900], evidence=draft.get("evidence") or []))
        # 原先这里单独生成一条「后端日志/对接表待写入（金山在线表）」，
        # 现已并入 step 6 的「填写金山在线六表」，避免同一件事出现两条待办。
        # Deduplicate gates by id.  An unassigned group has no supplier/batch
        # identity yet, so only identity gates are actionable; running the
        # full 13 steps would create noise for the wrong supplier.
        if batch.get("unassigned"):
            gates = [gate for gate in gates if int(gate.get("step") or 0) in {1, 2, 13}]
        gate_map = {gate["gate_id"]: gate for gate in gates}
        gates = list(gate_map.values())

        # 价格变动类待办按 SKU 合并。
        # 一个频繁调价的 SKU 能刷出上百条几乎重复的待办（实际见过 6046KF 一个
        # SKU 就 136 条），员工翻十页都是同一件事。同 SKU 只保留一条，
        # 标题带累计次数，detail 放最近一次，历史留在变更记录里。
        price_gates: list[dict] = []  # 价格提醒已下线（2026-11-13），此处保留结构不再取数
        if len(price_gates) > 1:
            by_sku: dict[str, list[dict]] = {}
            for g in price_gates:
                by_sku.setdefault(str(g.get("sku") or ""), []).append(g)
            merged_price: list[dict] = []
            for sku_key, group in by_sku.items():
                if len(group) == 1:
                    merged_price.append(group[0])
                    continue
                keep = dict(group[-1])  # 最后生成的一条 = 最近一次
                keep["title"] = f"{sku_key or 'SKU'} 价格变动提醒待确认（共 {len(group)} 次）"
                keep["detail"] = (
                    f"该 SKU 累计 {len(group)} 次价格变动，最近一次：\n\n"
                    + str(group[-1].get("detail") or "")[:400]
                    + f"\n\n（已合并 {len(group)} 条同类待办，完整历史见变更记录）"
                )
                keep["evidence"] = [e for g in group for e in (g.get("evidence") or [])][:10]
                merged_price.append(keep)
            drop = {id(g) for g in price_gates}
            gates = [g for g in gates if id(g) not in drop] + merged_price
        all_gates.extend(gates)

        batch["gates"] = gates
        batch["gate_count"] = len(gates)
        batch["steps"] = build_steps(
            batch, sku_records, questions, gates,
            unassigned=bool(batch.get("unassigned")),
            ota_written=True,
            netdisk_access=netdisk_access,
            manifest_count=len(manifest),
            drafts=drafts,
            daily_log={"log_id": f"LOG-{_digest(batch.get('batch_id'), 'daily')}", "destination": "金山文档｜后端-工作日志（KDocs）"},
        )
        batch["daily_log"] = build_daily_log(batch, sku_records, questions, gates)
        batch["notification_drafts"] = drafts
        batch_results.append(batch)

    # Global change scan.  Some changes are announced in an internal update
    # group that is not a supplier batch (for example F9294 price changes).
    # They still need a price alert / confirmation, so they are attached to a
    # matching batch when possible and otherwise shown as "待归属".
    existing_change_keys = {
        (str(change.get("sku") or ""), str(change.get("field") or ""), str(change.get("summary") or "")[:80])
        for change in all_changes
    }
    for change in detect_changes(messages, directory):
        key = (str(change.get("sku") or ""), str(change.get("field") or ""), str(change.get("summary") or "")[:80])
        if key in existing_change_keys:
            continue
        existing_change_keys.add(key)
        matched = next(
            (
                batch for batch in batch_results
                if (change.get("supplier_code") and batch.get("supplier_code") == change.get("supplier_code"))
                or (change.get("sku") and any(sku.get("sku") == change.get("sku") for sku in batch.get("skus") or []))
            ),
            None,
        )
        change["batch_id"] = matched.get("batch_id") if matched else "待归属"
        change.setdefault("supplier_code", (matched or {}).get("supplier_code") or "")
        pseudo = {
            "batch_id": change["batch_id"],
            "batch_no": (matched or {}).get("batch_no") or "",
            "supplier_code": change.get("supplier_code") or "",
            "supplier_name": (matched or {}).get("supplier_name") or "",
            "batch_status": "待确认",
            "gate_count": 0,
        }
        # 「价格变动提醒待确认」已删除（2026-11-13 用户要求，所有批次都不要）
        # 未分配变更里的价格变动同样不再生成待办和提醒草稿
        # 库存/补货、产品信息、物流的变更不再生成「通知待发送」待办（2026-11-05 删除）：
        # 供应商本来就会在群里说，数据组整理完直接改表就行，多一条通知待办纯属噪音。
        all_changes.append(change)

    # Ota draft is generated after all batches are assembled.
    ota_rows = build_ota_rows({"batches": batch_results})
    ota_path = settings.reports_dir / "ota_draft.xlsx"
    ota_meta = write_ota_draft(ota_path, ota_rows, source_path=None)

    # AI evidence annotation.  Rules can flag a missing field but cannot say
    # which messages caused the flag; the model reads the batch and cites
    # them.  Runs concurrently because the model is a reasoning model.
    try:
        import os as _os
        from concurrent.futures import ThreadPoolExecutor

        from .insight import annotate_batch
        from .insight import annotate_template
        from .llm_proxy import ProxyClient

        if _os.getenv("AGENT_NO_AI_EVIDENCE") != "1":
            _client = ProxyClient.from_settings(settings)
            if _client:
                _gates_by_batch: dict[str, list[dict[str, Any]]] = {}
                for _gate in all_gates:
                    _gates_by_batch.setdefault(str(_gate.get("batch_id") or ""), []).append(_gate)
                _targets = [
                    (_batch, _gates_by_batch.get(str(_batch.get("batch_id") or "")) or [])
                    for _batch in batch_results
                ]
                _targets = [(batch, gates) for batch, gates in _targets if gates and (batch.get("messages") or [])]
                from concurrent.futures import as_completed

                _cache = _run_cache
                _total = len(_targets)
                _done = 0
                _cached = 0
                # 2 核机器上 12 并发会把请求堆死（实测覆盖率从 64% 掉到 22%），
                # 6 是这台机器的实际上限。
                with ThreadPoolExecutor(max_workers=6) as _pool:
                    _futures = [
                        _pool.submit(annotate_batch, pair[0], pair[1], _client, cache=_cache)
                        for pair in _targets
                    ]
                    for _future in as_completed(_futures):
                        _done += 1
                        try:
                            _future.result()
                        except Exception:
                            pass
                        _note("ai", f"证据判断 {_done}/{_total} 个批次")
                _ai_cache.save(_ai_cache_path, _cache)
    except Exception:
        # Annotation is an enhancement; never let it break the run.
        pass

    # 模型可能部分失败或整条链不可用；用规则模板把空缺补齐。
    # 这样每条待办都有「为什么需要确认、缺什么」，不再出现只有标题的条目。
    try:
        _by_batch: dict[str, list[dict[str, Any]]] = {}
        for _g in all_gates:
            _by_batch.setdefault(str(_g.get("batch_id") or ""), []).append(_g)
        for _gs in _by_batch.values():
            annotate_template({}, _gs)
    except Exception:
        pass

    # Interactive requests: the agent turns the "give me something" gates into
    # questions the operator answers directly in the workbench.
    from .requests import build_request

    requests_out = []
    for _batch in batch_results:
        if not (_batch.get("skus") or []):
            continue
        requests_out.append(build_request(
            batch_id=str(_batch.get("batch_id") or ""),
            supplier_code=str(_batch.get("supplier_code") or ""),
            sku="",
            step=0,
            kind="opinion",
            title=f"{_batch.get('batch_id')} 流程意见：整理规则是否需要调整",
            detail=(
                f"本批 {len(_batch.get('skus') or [])} 个 SKU 已按标准流程整理。"
                "如果这批资料有特殊要求（例如某些字段不用补、类目判断不同、供应商习惯不同），"
                "请在这里写下来，下一轮执行会按你的意见调整。"
            ),
            evidence=[],
        ))
    for gate in all_gates:
        kind = str(gate.get("kind") or "")
        if kind not in {"file_write", "send", "financial", "unknown"}:
            continue
        requests_out.append(build_request(
            batch_id=str(gate.get("batch_id") or ""),
            supplier_code=str(gate.get("supplier_code") or ""),
            sku=str(gate.get("sku") or ""),
            step=int(gate.get("step") or 0),
            kind={"file_write": "permission", "send": "confirm", "financial": "confirm", "unknown": "value"}[kind],
            title=str(gate.get("title") or ""),
            detail=str(gate.get("detail") or ""),
            evidence=gate.get("evidence") or [],
        ))

    # Gaps, gate summary, step summary.
    step_summary = []
    for definition in STEPS:
        statuses = [next((step.get("status") for step in batch.get("steps") or [] if step.get("seq") == definition["seq"]), "pending") for batch in batch_results]
        step_summary.append({
            **definition,
            "status": _aggregate_status(statuses),
            "status_label": STEP_STATUS_LABELS.get(_aggregate_status(statuses), _aggregate_status(statuses)),
            "batch_count": len(statuses),
            "completed_count": sum(1 for status in statuses if status == "completed"),
            "action_required_count": sum(1 for status in statuses if status == "action_required"),
            "blocked_count": sum(1 for status in statuses if status == "blocked"),
        })

    gate_counts = Counter(gate.get("kind") for gate in all_gates)
    pending_gates = [gate for gate in all_gates if gate.get("status") == "pending"]
    summary = {
        "batch_count": len(batch_results),
        "sku_count": len(all_skus),
        "question_count": len(all_questions),
        "gate_count": len(all_gates),
        "pending_gate_count": len(pending_gates),
        "gate_kind_counts": dict(gate_counts),
        "change_count": len(all_changes),
        "price_alert_count": sum(1 for change in all_changes if change.get("field") == "价格"),
        "notification_draft_count": len(all_drafts),
        "naming_issue_count": sum(len((sku.get("naming") or {}).get("issues") or []) for batch in batch_results for sku in batch.get("skus") or []),
        "netdisk_accessible": any(batch.get("netdisk_access", {}).get("accessible") for batch in batch_results),
        "netdisk_error": next((batch.get("netdisk_access", {}).get("error") for batch in batch_results if not batch.get("netdisk_access", {}).get("accessible")), None),
        "ota_draft": str(ota_path),
        "ota_rows": len(ota_rows),
        "step_status_counts": dict(Counter(step["status"] for step in step_summary)),
        "generated_at": now_iso(),
    }
    run = {
        "run_id": datetime.now(SHANGHAI).strftime("%Y%m%dT%H%M%S"),
        "generated_at": summary["generated_at"],
        "data_cutoff": _max_time(messages),
        "message_count": len(messages),
        "conversation_count": len(conversations),
        "summary": summary,
        "steps": step_summary,
        "batches": batch_results,
        "zero_stock_reviews": blocked_reviews,
        "skus": all_skus,
        "gates": all_gates,
        "questions": all_questions,
        "requests": requests_out,
        "changes": all_changes,
        "auto_updates": all_auto_updates,
        "notification_drafts": all_drafts,
        "ota_rows": ota_rows,
        "ota_meta": ota_meta,
        "netdisk": {
            "root": "\\\\192.0.2.42\\示例企业",
            "accessible": summary["netdisk_accessible"],
            "error": summary["netdisk_error"],
            "manifest": [item for batch in batch_results for item in batch.get("manifest") or []],
        },
        "naming": {
            "issue_count": summary["naming_issue_count"],
            "issues": [
                {"batch_id": batch.get("batch_id"), "sku": sku.get("sku"), "issues": (sku.get("naming") or {}).get("issues") or []}
                for batch in batch_results for sku in batch.get("skus") or []
                if (sku.get("naming") or {}).get("issues")
            ],
            "plan": [item for batch in batch_results for item in batch.get("manifest") or []],
        },
        "participant_directory": classification.get("participant_directory") or {},
        "unresolved_names": classification.get("unresolved_names") or [],
    }
    persist_run(settings, run, previous)
    return run


def persist_run(settings: Settings, run: dict[str, Any], previous: dict[str, dict[str, Any]] | None = None) -> None:
    conn = connect(settings.db_path)
    ensure_sop_schema(conn)
    conn.execute(
        "INSERT OR REPLACE INTO sop_runs(run_id,generated_at,data_cutoff,summary_json) VALUES (?,?,?,?)",
        (run["run_id"], run["generated_at"], run.get("data_cutoff"), _json(run["summary"])),
    )
    for sku in run.get("skus") or []:
        conn.execute(
            "INSERT OR REPLACE INTO sop_tasks(task_id,run_id,batch_id,supplier_code,sku,status,payload_json,updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (sku.get("task_id"), run["run_id"], sku.get("batch_id"), sku.get("supplier_code"), sku.get("sku"), sku.get("status"), _json(sku), run["generated_at"]),
        )
    for gate in run.get("gates") or []:
        existing = conn.execute("SELECT status, created_at, resolved_at, resolution FROM sop_gates WHERE gate_id=?", (gate["gate_id"],)).fetchone()
        if existing:
            conn.execute(
                "UPDATE sop_gates SET run_id=?, batch_id=?, step=?, kind=?, title=?, detail=?, evidence_json=? WHERE gate_id=?",
                (run["run_id"], gate.get("batch_id"), gate.get("step"), gate.get("kind"), gate.get("title"), gate.get("detail"), _json(gate.get("evidence") or []), gate["gate_id"]),
            )
        else:
            conn.execute(
                "INSERT INTO sop_gates(gate_id,run_id,batch_id,step,kind,title,detail,evidence_json,status,created_at,resolved_at,resolution) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (gate["gate_id"], run["run_id"], gate.get("batch_id"), gate.get("step"), gate.get("kind"), gate.get("title"), gate.get("detail"), _json(gate.get("evidence") or []), gate.get("status") or "pending", gate.get("created_at") or run["generated_at"], gate.get("resolved_at"), gate.get("resolution")),
            )
    for sku in run.get("skus") or []:
        key = sku.get("task_id") or f"{sku.get('batch_id')}::{sku.get('sku')}"
        conn.execute(
            "INSERT OR REPLACE INTO sop_snapshots(snapshot_key,captured_at,payload_json) VALUES (?,?,?)",
            (key, run["generated_at"], _json(_snapshot_payload(sku))),
        )
    for change in run.get("changes") or []:
        conn.execute(
            "INSERT OR REPLACE INTO sop_changes(change_id,run_id,batch_id,supplier_code,sku,field,old_value,new_value,summary,status,evidence_json,detected_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                change.get("change_id"), run["run_id"], change.get("batch_id"), change.get("supplier_code"), change.get("sku"),
                change.get("field"), _display(change.get("old_value")), _display(change.get("new_value")), change.get("summary"),
                change.get("status"), _json(change.get("evidence") or []), change.get("detected_at"),
            ),
        )
    from .requests import upsert_request

    for request in run.get("requests") or []:
        upsert_request(conn, request)
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Gate review API
# ---------------------------------------------------------------------------


def list_gates(settings: Settings, status: str = "pending") -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    ensure_sop_schema(conn)
    if status == "all":
        rows = conn.execute("SELECT * FROM sop_gates ORDER BY step, batch_id, title").fetchall()
    else:
        rows = conn.execute("SELECT * FROM sop_gates WHERE status=? ORDER BY step, batch_id, title", (status,)).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["evidence"] = json.loads(item.get("evidence_json") or "[]")
        except json.JSONDecodeError:
            item["evidence"] = []
        item.pop("evidence_json", None)
        result.append(item)
    conn.close()
    return result


def resolve_gate(settings: Settings, gate_id: str, status: str, note: str = "") -> dict[str, Any]:
    if status not in {"approved", "rejected", "pending"}:
        raise ValueError("status must be approved/rejected/pending")
    conn = connect(settings.db_path)
    ensure_sop_schema(conn)
    row = conn.execute("SELECT * FROM sop_gates WHERE gate_id=?", (gate_id,)).fetchone()
    if not row:
        conn.close()
        raise KeyError(f"gate not found: {gate_id}")
    conn.execute(
        "UPDATE sop_gates SET status=?, resolved_at=?, resolution=? WHERE gate_id=?",
        (status, now_iso(), note, gate_id),
    )
    conn.commit()
    updated = dict(conn.execute("SELECT * FROM sop_gates WHERE gate_id=?", (gate_id,)).fetchone())
    conn.close()
    return updated


def gate_summary(settings: Settings) -> dict[str, Any]:
    gates = list_gates(settings, "all")
    counts = Counter(gate.get("status") for gate in gates)
    kinds = Counter(gate.get("kind") for gate in gates)
    pending = [
        {key: gate.get(key) for key in ("gate_id", "batch_id", "step", "kind", "title", "detail", "status")}
        for gate in gates if gate.get("status") == "pending"
    ]
    return {"total": len(gates), "by_status": dict(counts), "by_kind": dict(kinds), "pending": pending}


def _assign_batch_windows(batches: list[dict[str, Any]], messages: list[dict[str, Any]] | None = None) -> None:
    """给每个批次划分时间窗口，解决同群多批次互相串数据的问题。

    规则：同一群里，按声明时间排序，每个批次的窗口 =
         [本批声明时间, 同群下一个批次的声明时间)

    老供应商在旧群里又来新货时，新货那几条消息只属于新批次，
    不会被老批次拿去，也不会把老批次的尺寸库存带进新批次。
    """
    by_room: dict[str, list[dict[str, Any]]] = {}
    for batch in batches:
        roomid = str(batch.get("roomid") or "")
        by_room.setdefault(roomid, []).append(batch)
    for roomid, group in by_room.items():
        if not roomid:
            # 没有群的批次之间没有共享消息，不用切
            continue
        group.sort(key=lambda b: str(b.get("source_time") or ""))
        for idx, batch in enumerate(group):
            nxt = group[idx + 1] if idx + 1 < len(group) else None
            batch["window_end"] = str((nxt or {}).get("source_time") or "")

    # 窗口定好后，SKU 列表也要按窗口重算。
    # 否则每个批次都会列出整个群历史里出现过的所有 SKU，
    # 老批次的 SKU（A01）会出现在新批次（B01/C01）里。
    from .sop_extract import extract_skus

    for roomid, group in by_room.items():
        if not roomid:
            continue
        for batch in group:
            start = str(batch.get("source_time") or "")
            end = str(batch.get("window_end") or "")
            texts = []
            for msg in messages:
                if str(msg.get("roomid") or "") != roomid:
                    continue
                mt = str(msg.get("time") or "")
                if start and mt and mt < start:
                    continue
                if end and mt and mt >= end:
                    continue
                texts.append(str(msg.get("text") or ""))
            if not texts:
                continue
            found = extract_skus("\n".join(texts), str(batch.get("batch_no") or ""))
            if found:
                batch["skus"] = found


def _tag_sku_context(messages: list[dict[str, Any]], skus: list[str]) -> None:
    """给每条消息标注「它属于哪个 SKU」，就地写 _sku_context。

    规则：消息里点名了某个 SKU 就归它；没点名就沿用上一条的 SKU。
    这样「SKU：C01 尺寸…」+「库存 800」两条分开说时，库存能正确归到 C01。
    """
    current = ""
    alias_map = []
    for sku in skus:
        alias_map.append((sku, [a.lower() for a in _sku_aliases(sku)]))
    ordered = sorted(messages, key=lambda m: str(m.get("time") or ""))
    for msg in ordered:
        text = str(msg.get("text") or "").lower()
        hit = ""
        for sku, aliases in alias_map:
            if any(a in text for a in aliases):
                hit = sku
                break
        if hit:
            current = hit
        msg["_sku_context"] = current
