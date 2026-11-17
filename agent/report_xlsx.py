from __future__ import annotations

"""Python-only Excel reports for employee review.

This replaces the former Node/@oai/artifact-tool exporter so the package runs
on an employee PC without Node, Codex runtimes, or hard-coded Administrator
paths.  Images are linked (not embedded) to keep the workbook small and
portable; the HTML report remains the rich image view.
"""

from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterable

SHANGHAI = timezone(timedelta(hours=8))


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "、".join(_text(item) for item in value if _text(item))
    if isinstance(value, dict):
        return "；".join(f"{key}:{_text(val)}" for key, val in value.items() if _text(val))
    return str(value)


def _short(value: Any, limit: int = 1200) -> str:
    raw = _text(value)
    return raw if len(raw) <= limit else raw[: limit - 1] + "…"


def _time(value: Any) -> str:
    raw = _text(value)
    return raw.replace("T", " ")[:23] if raw else ""


def _role(person: dict[str, Any] | None) -> str:
    person = person or {}
    return str(person.get("role_label") or person.get("role") or "待确认")


def _name(person: dict[str, Any] | None) -> str:
    person = person or {}
    return str(person.get("name") or person.get("id") or "未标注")


def _file_link(cell: Any, path: str) -> None:
    if not path:
        return
    try:
        cell.hyperlink = Path(path).resolve().as_uri()
        cell.style = "Hyperlink"
    except Exception:
        cell.value = path


def _safe_sheet_title(value: str) -> str:
    return (value or "Sheet")[:31]


def _table(workbook: Any, title: str, headers: list[tuple[str, int]], rows: Iterable[list[Any]]) -> Any:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    sheet = workbook.create_sheet(_safe_sheet_title(title))
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(color="FFFFFF", bold=True)
    for index, (header, width) in enumerate(headers, start=1):
        cell = sheet.cell(row=1, column=index, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        sheet.column_dimensions[get_column_letter(index)].width = width
    count = 1
    for row_index, row in enumerate(rows, start=2):
        count = row_index
        for column, value in enumerate(row, start=1):
            cell = sheet.cell(row=row_index, column=column, value=_short(value))
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    sheet.freeze_panes = "A2"
    if count >= 2:
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{count}"
    return sheet


def _conversation_rows(report: dict[str, Any]) -> list[list[Any]]:
    rows = []
    for conversation in report.get("conversations") or []:
        people = "、".join(f"{_name(p)}（{_role(p)}）" for p in conversation.get("participants") or [])
        rows.append([
            conversation.get("conversation_id"),
            conversation.get("display_name"),
            conversation.get("role_label") or "待确认",
            conversation.get("channel_label") or conversation.get("channel"),
            people,
            _time(conversation.get("first_time")),
            _time(conversation.get("last_time")),
            len(conversation.get("messages") or []),
        ])
    return rows


def _message_rows(report: dict[str, Any]) -> list[list[Any]]:
    rows = []
    for conversation in report.get("conversations") or []:
        for message in conversation.get("messages") or []:
            sender = message.get("sender") or {}
            recipients = "、".join(f"{_name(p)}（{_role(p)}）" for p in message.get("recipients") or [])
            media = "、".join(str(item.get("file_path") or item.get("file_name") or "") for item in message.get("media") or [])
            rows.append([
                _time(message.get("time")),
                conversation.get("display_name"),
                _name(sender),
                _role(sender),
                message.get("direction_label") or message.get("direction") or "方向待确认",
                recipients,
                message.get("channel_label") or message.get("channel") or "",
                message.get("msgtype"),
                message.get("text"),
                message.get("path"),
                media,
            ])
    return rows


def _attachment_rows(report: dict[str, Any]) -> list[list[Any]]:
    seen: set[str] = set()
    rows = []
    for conversation in report.get("conversations") or []:
        for message in conversation.get("messages") or []:
            sender = message.get("sender") or {}
            for asset in message.get("media") or []:
                key = str(asset.get("file_path") or asset.get("file_name") or "")
                if not key or key in seen:
                    continue
                seen.add(key)
                rows.append([
                    asset.get("file_name") or Path(str(asset.get("file_path") or "")).name,
                    asset.get("media_type"),
                    asset.get("byte_size"),
                    asset.get("file_path"),
                    "已下载" if asset.get("file_path") else "未下载",
                    _name(sender),
                    _role(sender),
                    _time(message.get("time")),
                    conversation.get("display_name"),
                    message.get("source_msgid"),
                ])
            for mention in message.get("file_mentions") or []:
                key = f"mention:{mention.get('filename')}:{mention.get('status')}"
                if not mention.get("filename") or key in seen:
                    continue
                seen.add(key)
                rows.append([
                    mention.get("filename"),
                    mention.get("media_type"),
                    mention.get("byte_size"),
                    mention.get("file_path"),
                    mention.get("status") or "提到",
                    _name(sender),
                    _role(sender),
                    _time(message.get("time")),
                    conversation.get("display_name"),
                    message.get("source_msgid"),
                ])
    return rows


def _image_rows(report: dict[str, Any]) -> list[list[Any]]:
    rows = []
    for conversation in report.get("conversations") or []:
        for message in conversation.get("messages") or []:
            for asset in message.get("media") or []:
                if str(asset.get("media_type") or "") != "image" and str(asset.get("file_name") or "").lower().endswith((".jpg", ".jpeg", ".png")) is False:
                    continue
                path = str(asset.get("file_path") or "")
                rows.append([
                    asset.get("file_name") or Path(path).name,
                    path,
                    asset.get("byte_size"),
                    _time(message.get("time")),
                    _name(message.get("sender") or {}),
                    conversation.get("display_name"),
                ])
    return rows


def _sku_rows(report: dict[str, Any]) -> list[list[Any]]:
    rows = []
    for sku in report.get("sku_candidates") or []:
        count = 0
        for conversation in report.get("conversations") or []:
            for message in conversation.get("messages") or []:
                if str(sku).lower() in str(message.get("text") or "").lower():
                    count += 1
        rows.append([sku, count, "待人工核对"])
    return rows


def _flow_rows(report: dict[str, Any]) -> list[list[Any]]:
    return [
        [step.get("seq"), step.get("title"), step.get("status"), step.get("evidence"), step.get("note")]
        for step in report.get("flow") or []
    ]


def write_message_xlsx(report: dict[str, Any], reports_dir: Path) -> dict[str, str]:
    try:
        import openpyxl
    except Exception as exc:
        raise RuntimeError(f"openpyxl 不可用：{type(exc).__name__}") from exc
    reports_dir.mkdir(parents=True, exist_ok=True)

    conversations_path = reports_dir / "conversations.xlsx"
    all_messages_path = reports_dir / "all_messages.xlsx"
    generated = _time(report.get("generated_at")) or datetime.now(SHANGHAI).isoformat()

    # conversations workbook
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    _table(wb, "会话总览", [
        ("会话 ID", 30), ("会话名称", 28), ("身份", 14), ("渠道", 12), ("参与者", 50),
        ("开始时间", 22), ("结束时间", 22), ("消息数", 8),
    ], _conversation_rows(report))
    _table(wb, "消息明细", [
        ("时间", 22), ("会话", 24), ("发送人", 16), ("身份", 10), ("沟通方向", 16),
        ("@接收方", 24), ("渠道", 10), ("类型", 8), ("内容", 80), ("嵌套路径", 24), ("附件", 50),
    ], _message_rows(report))
    _table(wb, "附件索引", [
        ("文件名", 36), ("类型", 8), ("字节", 10), ("本地路径", 50), ("状态", 12),
        ("发送人", 16), ("身份", 10), ("时间", 22), ("会话", 24), ("消息 ID", 30),
    ], _attachment_rows(report))
    _table(wb, "图片预览", [
        ("文件名", 36), ("本地路径", 60), ("字节", 10), ("时间", 22), ("发送人", 16), ("会话", 24),
    ], _image_rows(report))
    _table(wb, "SKU核对", [("SKU", 24), ("出现次数", 10), ("状态", 12)], _sku_rows(report))
    _table(wb, "SOP结果", [("序号", 6), ("步骤", 30), ("状态", 14), ("证据/说明", 80), ("备注", 40)], _flow_rows(report))
    _table(wb, "核对说明", [("项目", 24), ("值", 80)], [
        ["生成时间", generated],
        ["源数据库", report.get("source_db")],
        ["SOP 文件", report.get("sop_path")],
        ["主消息数", report.get("message_count")],
        ["会话数", report.get("conversation_count")],
        ["SKU 候选", "、".join(report.get("sku_candidates") or [])],
        ["待确认身份", "、".join(report.get("unresolved_names") or [])],
        ["说明", "图片仅提供本地路径/超链接，未嵌入工作簿；HTML 报告可查看图片。"],
    ])
    wb.save(conversations_path)

    # all_messages workbook
    wb2 = openpyxl.Workbook()
    wb2.remove(wb2.active)
    _table(wb2, "主消息", [
        ("seq", 6), ("时间", 22), ("发送人", 16), ("roomid", 30), ("类型", 8), ("内容", 90),
        ("附件数", 8), ("嵌套数", 8),
    ], [
        [m.get("seq"), _time(m.get("time")), m.get("from"), m.get("roomid"), m.get("msgtype"),
         m.get("text"), len(m.get("media") or []), len(m.get("nested") or [])]
        for m in report.get("messages") or []
    ])
    _table(wb2, "嵌套消息", [
        ("父 seq", 8), ("路径", 30), ("深度", 6), ("时间", 22), ("发送人", 16), ("类型", 8), ("内容", 90),
    ], [
        [m.get("seq"), child.get("path"), child.get("depth"), _time(child.get("msgtime")), child.get("sender"),
         child.get("msgtype"), child.get("text")]
        for m in report.get("messages") or [] for child in m.get("nested") or []
    ])
    _table(wb2, "附件索引", [
        ("文件名", 36), ("类型", 8), ("字节", 10), ("本地路径", 50), ("状态", 12),
        ("发送人", 16), ("身份", 10), ("时间", 22), ("会话", 24), ("消息 ID", 30),
    ], _attachment_rows(report))
    _table(wb2, "SKU核对", [("SKU", 24), ("出现次数", 10), ("状态", 12)], _sku_rows(report))
    _table(wb2, "SOP结果", [("序号", 6), ("步骤", 30), ("状态", 14), ("证据/说明", 80), ("备注", 40)], _flow_rows(report))
    _table(wb2, "核对说明", [("项目", 24), ("值", 80)], [
        ["生成时间", generated],
        ["源数据库", report.get("source_db")],
        ["主消息数", report.get("message_count")],
        ["会话数", report.get("conversation_count")],
        ["说明", "本工作簿由 Python/openpyxl 生成，不依赖 Node 或 Codex 运行时。"],
    ])
    wb2.save(all_messages_path)

    return {"conversations_xlsx": str(conversations_path), "all_messages_xlsx": str(all_messages_path)}
