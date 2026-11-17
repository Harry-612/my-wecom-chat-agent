"""Apply detected changes to the SKU fields automatically.

The SOP already detects changes (price / stock / product info / logistics) by
comparing messages and snapshots, but it only produced "please confirm" items.
The operator asked for the opposite: once a change is detected, fold it into
the SKU data immediately, leave an audit trail, and only *notify* afterwards.

This module never sends anything.  It only updates the in-memory SKU record
for the current run and returns an audit trail; the run output and the change
table carry the record.
"""

from __future__ import annotations

import json
from typing import Any

FIELD_KEYS = [
    "stock", "stock_note", "pickup_ddp_price", "dropship_price",
    "product_dimensions", "package_dimensions", "net_weight", "gross_weight",
    "product_color", "packaging_language", "shipping_method", "product_link",
    "certifications", "category", "replenishment_plan",
]

# Chinese field labels used by the change detector -> structured field keys.
LABEL_TO_KEY = {
    "库存": "stock",
    "库存/补货": "stock",
    "补货": "replenishment_plan",
    "价格": "pickup_ddp_price",
    "自提价格": "pickup_ddp_price",
    "一件代发价格": "dropship_price",
    "产品信息": "",
    "物流": "shipping_method",
    "尺寸": "product_dimensions",
    "重量": "net_weight",
    "颜色": "product_color",
    "包装语言": "packaging_language",
    "产品链接": "product_link",
    "认证": "certifications",
    "类目": "category",
}

SYSTEM = (
    "你是供应商资料整理助手。下面给出若干条已检测到的变更（含供应商、SKU、变更字段、旧值、新值、原文摘要），"
    "以及相关 SKU 的当前字段。请判断每条变更应当更新哪个字段，并给出规范化的新值。\n"
    "可用字段：" + "、".join(FIELD_KEYS) + "\n"
    "规则：\n"
    "1. 只输出你能确定字段的变更；无法映射到上述字段的，不要输出；\n"
    "2. 新值必须来自变更内容，不得推测或补全；无法确定具体数值时不要输出该条；\n"
    "3. 只输出 JSON 数组，元素形如 {\"change_id\": \"CHG-001\", \"field\": \"stock\", \"value\": \"120\"}；\n"
    "4. 不要输出解释、不要 Markdown 代码块。"
)


def _extract_json(text: str) -> list[dict[str, Any]] | None:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned
    start, end = cleaned.find("["), cleaned.rfind("]")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None


def apply_changes(
    sku_records: list[dict[str, Any]],
    changes: list[dict[str, Any]],
    client: Any,
    *,
    batch_id: str = "",
    cache: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Fold detected changes into the SKU records; return the audit trail."""
    if not changes or not sku_records or client is None:
        return []

    # Same changes + same SKUs means the same answer: skip the model call.
    cache_key = ""
    if cache is not None:
        from .ai_cache import changes_key

        cache_key = changes_key(batch_id, changes, sku_records)
        cached = cache.get(cache_key)
        if isinstance(cached, list):
            return cached
    payload = {
        "changes": [
            {
                "change_id": str(change.get("change_id") or ""),
                "sku": str(change.get("sku") or ""),
                "field_label": str(change.get("field") or ""),
                "old": str(change.get("old_value") or ""),
                "new": str(change.get("new_value") or ""),
                "summary": str(change.get("summary") or "")[:120],
            }
            for change in changes[:25]
        ],
        "skus": [
            {
                "sku": str(record.get("sku") or ""),
                "fields": {
                    key: str(value)
                    for key, value in (record.get("fields") or {}).items()
                    if key in FIELD_KEYS and value not in (None, "")
                },
            }
            for record in sku_records[:12]
        ],
    }
    try:
        response = client.chat(
            [{"role": "system", "content": SYSTEM},
             {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
            temperature=0.1,
            max_tokens=2000,
        )
    except Exception:
        return []
    choices = response.get("choices") or []
    content = str((choices[0].get("message") or {}).get("content") or "") if choices else ""
    parsed = _extract_json(content) or []

    by_id = {str(change.get("change_id") or ""): change for change in changes}
    by_sku = {str(record.get("sku") or ""): record for record in sku_records}
    applied: list[dict[str, Any]] = []
    for entry in parsed:
        change = by_id.get(str(entry.get("change_id") or ""))
        field = str(entry.get("field") or "").strip()
        value = str(entry.get("value") or "").strip()
        if not change or field not in FIELD_KEYS or not value:
            continue
        sku = str(change.get("sku") or "").strip()
        targets = [by_sku[sku]] if sku in by_sku else list(by_sku.values())
        for record in targets:
            fields = record.setdefault("fields", {})
            old = fields.get(field)
            if str(old or "").strip() == value:
                continue
            fields[field] = value
            fields.setdefault("_auto_updates", []).append({
                "field": field,
                "old": str(old or ""),
                "new": value,
                "change_id": change.get("change_id"),
                "message_id": (change.get("evidence") or [{}])[0].get("msgid") if isinstance(change.get("evidence"), list) else "",
                "applied_at": change.get("detected_at") or "",
            })
            applied.append({
                "batch_id": batch_id or change.get("batch_id") or "",
                "sku": record.get("sku"),
                "field": field,
                "old_value": str(old or ""),
                "new_value": value,
                "change_id": change.get("change_id"),
                "source": "model",
                "auto_applied": True,
            })
            change["status"] = "auto_applied"
            change["applied_field"] = field
            change["applied_value"] = value
    if cache is not None and cache_key:
        cache[cache_key] = applied
    return applied
