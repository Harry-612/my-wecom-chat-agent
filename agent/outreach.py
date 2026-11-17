from __future__ import annotations

"""SOP-driven supplier question drafts.

This module prepares a reviewable message and routing evidence.  It does not
send anything; the outbound adapter is a separate, gated module.
"""

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone, timedelta
from typing import Iterable


SHANGHAI = timezone(timedelta(hours=8))

FIELD_QUESTIONS = {
    "product_dimensions": "请提供每个 SKU 的产品长×宽×高和单位，并附尺寸图。",
    "package_dimensions": "请提供每个 SKU 的包装长×宽×高和单位。",
    "net_weight": "请提供每个 SKU 的净重和单位。",
    "gross_weight": "请提供每个 SKU 的毛重和单位。",
    "product_color": "请确认每个 SKU 可提供的产品颜色；多个颜色请逐个列出并关联 SKU。",
    "product_images": "请提供每个 SKU 的白底图、尺寸图和场景图。",
    "manual": "请提供每个 SKU 对应的说明书。",
    "product_link": "请提供每个 SKU 对应且可访问的产品链接。",
    "packaging_language": "请确认产品包装是中文包装、英文包装还是空白包装。",
}


@dataclass(frozen=True)
class SupplierQuestionDraft:
    supplier_code: str
    supplier_name: str
    batch_no: str
    roomid: str
    missing_fields: tuple[str, ...]
    content: str
    channel_expectation: str
    requires_group_inspection: bool
    send_status: str
    created_at: str

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def create_supplier_question_draft(
    *,
    supplier_code: str,
    supplier_name: str,
    batch_no: str,
    roomid: str,
    missing_fields: Iterable[str],
) -> SupplierQuestionDraft:
    supplier_code = str(supplier_code or "").strip()
    supplier_name = str(supplier_name or "").strip()
    batch_no = str(batch_no or "").strip()
    roomid = str(roomid or "").strip()
    fields = tuple(dict.fromkeys(str(field).strip() for field in missing_fields if str(field).strip()))
    unknown = tuple(field for field in fields if field not in FIELD_QUESTIONS)
    if not supplier_code or not supplier_name or not batch_no or not roomid:
        raise ValueError("supplier_code, supplier_name, batch_no and roomid are required")
    if unknown:
        raise ValueError(f"unsupported missing fields: {', '.join(unknown)}")
    if not fields:
        raise ValueError("missing_fields cannot be empty")
    lines = [
        f"您好，我们正在整理 {supplier_name}（供应商代码：{supplier_code}）批次 {batch_no} 的资料。",
        "麻烦按 SKU 补充以下信息：",
    ]
    lines.extend(f"{index}. {FIELD_QUESTIONS[field]}" for index, field in enumerate(fields, 1))
    lines.append("请在回复中保留 SKU 与文件的对应关系，谢谢。")
    return SupplierQuestionDraft(
        supplier_code=supplier_code,
        supplier_name=supplier_name,
        batch_no=batch_no,
        roomid=roomid,
        missing_fields=fields,
        content="\n".join(lines),
        channel_expectation="supplier_group",
        requires_group_inspection=True,
        send_status="draft_pending_human_confirmation",
        created_at=datetime.now(SHANGHAI).isoformat(),
    )


def write_draft(path: str, draft: SupplierQuestionDraft) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(draft.as_dict(), handle, ensure_ascii=False, indent=2)
