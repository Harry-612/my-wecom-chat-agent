from __future__ import annotations

import json
import re
from html import escape
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from .config import Settings
from .conversations import build_conversations
from .db import connect, recent_messages


CN = re.compile(r"[\u4e00-\u9fff]")
SKU = re.compile(r"\b[A-Za-z][A-Za-z0-9_-]{2,}\b")


def _load_sop_steps(path: Path) -> list[dict[str, Any]]:
    """Read the authoritative main_flow entries without requiring a YAML runtime."""
    steps: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_main_flow = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("main_flow:"):
            in_main_flow = True
            continue
        if in_main_flow and line and not line.startswith(" "):
            break
        if not in_main_flow:
            continue
        match = re.match(r"\s*-\s+seq:\s*(\d+)\s*$", line)
        if match:
            if current:
                steps.append(current)
            current = {"seq": int(match.group(1))}
            continue
        if current is None:
            continue
        pair = re.match(r"\s{4}(actor|title|automation_level|summary|note):\s*(.*)$", line)
        if pair:
            key, value = pair.groups()
            value = value.strip().strip('"')
            if value not in {">-", "|", ""}:
                current[key] = value
    if current:
        steps.append(current)
    return steps


def _message_text(raw: dict[str, Any]) -> str:
    if raw.get("msgtype") == "text":
        return str((raw.get("text") or {}).get("content") or "")
    if raw.get("msgtype") == "chatrecord":
        record = raw.get("chatrecord") or {}
        title = record.get("title") or "群聊记录"
        snippets: list[str] = []
        for item in record.get("item") or []:
            kind = item.get("type")
            content = item.get("content")
            if kind in {"ChatRecordText", "chatrecord"} and isinstance(content, str):
                try:
                    decoded = json.loads(content)
                    if isinstance(decoded, dict) and decoded.get("content"):
                        snippets.append(str(decoded["content"]))
                except json.JSONDecodeError:
                    pass
            elif kind in {"ChatRecordFile", "ChatRecordImage"}:
                snippets.append(f"[{kind}]")
            if len(snippets) >= 5:
                break
        return f"[{title}] " + " | ".join(snippets)
    return f"[{raw.get('msgtype', 'unknown')}]"


def _check_sku(value: str) -> dict[str, Any]:
    return {"rule": "sku_no_chinese", "value": value, "passed": not bool(CN.search(value)), "severity": "error"}


def build_report(settings: Settings, limit: int = 200) -> dict[str, Any]:
    conn = connect(settings.db_path)
    rows = list(reversed(recent_messages(conn, limit)))
    messages = []
    candidates: list[str] = []
    has_nested = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nested_messages'"
    ).fetchone() is not None
    has_server_media = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_assets'"
    ).fetchone() is not None
    # 云端采集库用 parent_msgid，本地同步库用 msgid，两种都要认
    _media_cols = {r[1] for r in conn.execute("PRAGMA table_info(media_files)").fetchall()}
    media_key = "parent_msgid" if "parent_msgid" in _media_cols else "msgid"
    # 群名注入已移到 conversations.build_conversations 内（它自己读库，这里改内存副本无效）。
    for row in rows:
        raw = json.loads(row["raw_json"])
        text = _message_text(raw)
        found = SKU.findall(text) if raw.get("msgtype") in {"text", "chatrecord"} else []
        candidates.extend(found)
        raw_time = row["msgtime"] or raw.get("time") or 0
        stamp = datetime.fromtimestamp(raw_time / 1000, timezone(timedelta(hours=8))) if raw_time else None
        media = [dict(x) for x in conn.execute(
            f"SELECT media_type,file_path,byte_size,error FROM media_files WHERE {media_key}=?",
            (row["msgid"],),
        ).fetchall()]
        if has_server_media:
            media.extend(dict(x) for x in conn.execute(
                "SELECT media_type,file_path,byte_size,error FROM media_assets WHERE parent_msgid=?",
                (row["msgid"],),
            ).fetchall())
        nested = []
        if has_nested:
            nested = [dict(x) for x in conn.execute(
                "SELECT path,depth,msgtime,msgtype,sender,text,raw_json FROM nested_messages "
                "WHERE parent_msgid=? ORDER BY path",
                (row["msgid"],),
            ).fetchall()]
        messages.append({"seq": row["seq"], "msgid": row["msgid"], "time": stamp.isoformat() if stamp else None, "from": row["from_user"], "roomid": row["roomid"], "msgtype": row["msgtype"], "text": text, "media": media, "nested": nested})
    conn.close()

    classification = build_conversations(settings)
    source_to_conversations: dict[str, list[str]] = {}
    for conversation in classification["conversations"]:
        for source_msgid in conversation.get("source_msgids", []):
            source_to_conversations.setdefault(source_msgid, []).append(conversation["conversation_id"])
    for message in messages:
        message["conversation_ids"] = source_to_conversations.get(message["msgid"], [])

    unique_skus = list(dict.fromkeys(candidates))
    checks = [_check_sku(sku) for sku in unique_skus]
    statuses = {
        1: ("completed", "已读取存档消息；需要从业务表 H 列补充等级"),
        2: ("completed" if messages else "blocked", "已记录消息证据；不会自动向资料群发消息"),
        3: ("requires_human", "需要开发/供应商确认合作流程、收款、发货、结算方式"),
        4: ("requires_human", "需要开发确认具体欧洲国家"),
        5: ("requires_human", "不会自动拉群或发消息"),
        6: ("completed", "当前数据库消息未附供应商 Excel，库存/尺寸/重量/价格规则待资料输入"),
        7: ("blocked", "尚未提供 SKU 资料目录；不会删除原始文件"),
        8: ("requires_human", "仅生成待办，不自动发送"),
        9: ("requires_human", "仅生成待办，不自动发送"),
        10: ("blocked", "需要供应商回复和资料表"),
        11: ("blocked", "未接入网盘写入接口"),
        12: ("requires_human", "不会自动发送企业微信消息"),
        13: ("requires_human", "需要后端工作日志和对接表"),
    }
    flow = []
    for step in _load_sop_steps(settings.sop_path):
        status, evidence = statuses.get(step["seq"], ("pending", "未配置执行器"))
        item = dict(step)
        item.update({"status": status, "evidence": evidence})
        if step["seq"] == 2:
            item["source_msgids"] = [m["msgid"] for m in messages]
        if step["seq"] == 6:
            item["checks"] = checks
        flow.append(item)
    # Senders the directory could not resolve: WeCom user ids appear when a
    # member has no contact record synced locally.  They are listed so the
    # operator can add a name mapping instead of reading "未解析" everywhere.
    unresolved_senders: dict[str, dict[str, Any]] = {}
    for conversation in classification["conversations"]:
        for message in conversation.get("messages") or []:
            sender = message.get("sender") or {}
            if str(sender.get("role") or "") != "unknown":
                continue
            key = str(sender.get("name") or "")
            if not key:
                continue
            entry = unresolved_senders.setdefault(key, {"sender": key, "count": 0, "sample": "", "conversation": ""})
            entry["count"] += 1
            if not entry["sample"]:
                entry["sample"] = str(message.get("text") or "")[:60]
                entry["conversation"] = str(conversation.get("display_name") or "")

    return _redacted(settings, {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_db": str(settings.db_path),
        "sop_path": str(settings.sop_path),
        "message_count": len(messages),
        "sku_candidates": unique_skus,
        "messages": messages,
        "flow": flow,
        "participant_directory": classification["participant_directory"],
        "unresolved_names": classification["unresolved_names"],
        "conversation_count": classification["conversation_count"],
        "conversations": classification["conversations"],
        "unresolved_senders": sorted(unresolved_senders.values(), key=lambda item: -item["count"]),
    })


def _redacted(settings: Settings, report: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of the report with any known credential masked."""
    from .redact import redact_payload, secret_values

    try:
        credentials = settings.credentials
    except Exception:
        credentials = {}
    secrets = secret_values(credentials, settings.data_home)
    if not secrets:
        return report
    return redact_payload(report, secrets)


def write_report(settings: Settings, report: dict[str, Any]) -> tuple[Path, Path]:
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    # Raw chat history may contain a credential that someone pasted in a
    # message. Mask it before anything is written to a shareable report.
    report = _redacted(settings, report)
    json_path = settings.reports_dir / "latest.json"
    md_path = settings.reports_dir / "latest.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        "# 资料整理轻量执行报告", "", f"生成时间：{report['generated_at']}",
        f"消息数：{report['message_count']}", f"会话数：{report.get('conversation_count', 0)}",
        f"SKU 候选：{', '.join(report['sku_candidates']) or '未识别'}",
        f"待确认身份：{', '.join(report.get('unresolved_names', [])) or '无'}", "",
        "## 会话分组",
    ]
    for conversation in report.get("conversations", []):
        people = "、".join(f"{p['name']}（{p['role_label']}）" for p in conversation.get("participants", [])) or "未标注"
        lines.append(f"### {conversation['display_name']} · {conversation['role_label']} · {conversation.get('channel_label', conversation.get('channel', '渠道待确认'))}")
        lines.append(f"- 会话 ID：`{conversation['conversation_id']}`")
        lines.append(f"- 沟通渠道：{conversation.get('channel_label', conversation.get('channel', '渠道待确认'))}")
        lines.append(f"- 参与者：{people}")
        lines.append(f"- 消息数：{len(conversation.get('messages', []))}")
        if conversation.get("file_mentions"):
            lines.append(
                "- 文件资料：" + "、".join(
                    f"{item['filename']}（{item['status']}）" for item in conversation["file_mentions"]
                )
            )
        for message in conversation.get("messages", []):
            sender = message.get("sender") or {}
            lines.append(
                f"  - {message.get('time') or ''} | {sender.get('name', '未标注')}（{sender.get('role_label', '待确认')}） | "
                f"{message.get('direction_label', '方向待确认')} | {message.get('msgtype', 'unknown')} | "
                f"{message.get('text') or '[媒体/无文字]'}"
            )
            recipients = message.get("recipients") or []
            if recipients:
                lines.append("    - @接收方：" + "、".join(f"{p['name']}（{p['role_label']}）" for p in recipients))
            evidence = message.get("evidence") or []
            if evidence:
                lines.append("    - 判断依据：" + "；".join(str(value) for value in evidence))
            mentioned = message.get("mentioned_people") or []
            if mentioned:
                lines.append("    - 识别到的相关人：" + "、".join(f"{p['name']}（{p['role_label']}）" for p in mentioned))
            for media in message.get("media", []):
                lines.append(f"    - 媒体：{media.get('media_type')} | {media.get('file_path')} | {media.get('byte_size') or 0} bytes")
            for mention in message.get("file_mentions", []):
                lines.append(f"    - 文件名：{mention.get('filename')} | {mention.get('status')} | {mention.get('file_path') or mention.get('reason', '')}")
        if conversation.get("unresolved_mentions"):
            lines.append(f"- 待确认名称：{', '.join(conversation['unresolved_mentions'])}")
        lines.append("")
    lines.extend(["## 主消息核对"])
    for m in report["messages"]:
        lines.append(f"- seq={m['seq']} | {m['time']} | {m['from']} | {m['msgtype']} | {m['text']}")
        for child in m.get("nested", []):
            child_time_value = child.get("msgtime") or 0
            child_time = (
                datetime.fromtimestamp(int(child_time_value) / 1000, timezone(timedelta(hours=8))).isoformat()
                if child_time_value
                else ""
            )
            lines.append(f"  - 嵌套 {child.get('path')} | {child_time} | {child.get('sender')} | {child.get('msgtype')} | {child.get('text')}")
        for asset in m.get("media", []):
            lines.append(f"  - 媒体 | {asset.get('media_type')} | {asset.get('file_path')} | {asset.get('byte_size') or 0} bytes")
    lines.extend(["", "## 按 A 列顺序执行结果"])
    for step in report["flow"]:
        lines.append(f"- {step['seq']}. {step['title']} — **{step['status']}**")
        if step.get("evidence"): lines.append(f"  - 证据/说明：{step['evidence']}")
        if step.get("note"): lines.append(f"  - 说明：{step['note']}")
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    conversation_report = {
        "generated_at": report["generated_at"],
        "source_db": report["source_db"],
        "participant_directory": report.get("participant_directory", {}),
        "unresolved_names": report.get("unresolved_names", []),
        "conversation_count": report.get("conversation_count", 0),
        "conversations": report.get("conversations", []),
    }
    (settings.reports_dir / "conversations.json").write_text(
        json.dumps(conversation_report, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    (settings.reports_dir / "conversations.md").write_text(
        "\n".join(lines[: lines.index("## 主消息核对")]) + "\n", encoding="utf-8"
    )

    def file_uri(value: object) -> str:
        if not value:
            return ""
        path = Path(str(value))
        try:
            return path.resolve().as_uri()
        except ValueError:
            return str(value)

    html_lines = [
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>",
        "<title>企业微信会话分类报告</title>",
        "<style>body{font-family:Segoe UI,Microsoft YaHei,sans-serif;margin:24px;line-height:1.55;color:#1f2937}"
        ".conversation{border:1px solid #d1d5db;border-radius:10px;padding:16px;margin:18px 0}"
        ".message{border-top:1px solid #e5e7eb;padding:10px 0}.badge{padding:2px 7px;border-radius:10px;background:#eef2ff}"
        ".employee{background:#dcfce7}.supplier{background:#fef3c7}.unknown{background:#fee2e2}"
        "img{max-width:360px;max-height:360px;display:block;margin:6px 0}small{color:#6b7280}</style></head><body>",
        f"<h1>企业微信会话分类报告</h1><p>生成时间：{escape(report['generated_at'])}；会话：{report.get('conversation_count', 0)}；主消息：{report['message_count']}</p>",
        f"<p>待确认身份：{escape(', '.join(report.get('unresolved_names', [])) or '无')}</p>",
    ]
    for conversation in report.get("conversations", []):
        html_lines.append("<section class='conversation'>")
        html_lines.append(
            f"<h2>{escape(conversation['display_name'])} "
            f"<span class='badge'>{escape(conversation['role_label'])}</span> "
            f"<span class='badge'>{escape(str(conversation.get('channel_label', conversation.get('channel', '渠道待确认'))))}</span></h2>"
        )
        html_lines.append(f"<p><small>会话 ID：{escape(conversation['conversation_id'])}</small></p>")
        people_html = "、".join(
            f"{escape(person['name'])}（<span class='badge {escape(person['role'])}'>{escape(person['role_label'])}</span>）"
            for person in conversation.get("participants", [])
        )
        html_lines.append(f"<p>参与者：{people_html or '未标注'}</p>")
        if conversation.get("file_mentions"):
            files_html = "、".join(
                f"{escape(item['filename'])}（{escape(item['status'])}）" for item in conversation["file_mentions"]
            )
            html_lines.append(f"<p>文件资料：{files_html}</p>")
        for message in conversation.get("messages", []):
            sender = message.get("sender") or {}
            html_lines.append("<div class='message'>")
            html_lines.append(
                f"<div><b>{escape(str(message.get('time') or ''))}</b> · "
                f"{escape(str(sender.get('name') or '未标注'))} "
                f"<span class='badge {escape(str(sender.get('role') or 'unknown'))}'>{escape(str(sender.get('role_label') or '待确认'))}</span> · "
                f"<span class='badge'>{escape(str(message.get('direction_label') or '方向待确认'))}</span> · "
                f"{escape(str(message.get('msgtype') or 'unknown'))}</div>"
            )
            text_value = str(message.get("text") or "[媒体/无文字]")
            html_lines.append(f"<div>{escape(text_value).replace(chr(10), '<br>')}</div>")
            recipients = message.get("recipients") or []
            if recipients:
                recipients_html = "、".join(
                    f"{escape(person['name'])}（<span class='badge {escape(person['role'])}'>{escape(person['role_label'])}</span>）"
                    for person in recipients
                )
                html_lines.append(f"<small>@接收方：{recipients_html}</small>")
            evidence = message.get("evidence") or []
            if evidence:
                html_lines.append(f"<small>判断依据：{escape('；'.join(str(value) for value in evidence))}</small>")
            mentioned = message.get("mentioned_people") or []
            if mentioned:
                mentioned_html = "、".join(
                    f"{escape(person['name'])}（<span class='badge {escape(person['role'])}'>{escape(person['role_label'])}</span>）"
                    for person in mentioned
                )
                html_lines.append(f"<small>识别到的相关人：{mentioned_html}</small>")
            for media in message.get("media", []):
                uri = file_uri(media.get("file_path"))
                path_text = escape(str(media.get("file_path") or ""))
                if media.get("media_type") == "image" and uri:
                    html_lines.append(f"<div><img src='{escape(uri)}' alt='图片'><a href='{escape(uri)}'>{path_text}</a></div>")
                elif uri:
                    html_lines.append(f"<div>📎 <a href='{escape(uri)}'>{path_text}</a></div>")
                else:
                    html_lines.append(f"<div>📎 {path_text}</div>")
            for mention in message.get("file_mentions", []):
                if mention.get("status") == "mentioned_only":
                    html_lines.append(
                        f"<div>📄 {escape(str(mention.get('filename') or ''))} "
                        f"<span class='badge unknown'>聊天中提到，当前无可下载标识</span></div>"
                    )
            if message.get("unresolved_mentions"):
                html_lines.append(f"<small>待确认名称：{escape(', '.join(message['unresolved_mentions']))}</small>")
            html_lines.append("</div>")
        html_lines.append("</section>")
    html_lines.append("</body></html>")
    html_content = "\n".join(html_lines)
    (settings.reports_dir / "conversations.html").write_text(html_content, encoding="utf-8")
    # Keep the original report filenames as stable aliases for existing users
    # who already opened all_messages.html/all_messages.json.
    (settings.reports_dir / "all_messages.json").write_text(
        json.dumps(report, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    (settings.reports_dir / "all_messages.md").write_text(
        "\n".join(lines[: lines.index("## 主消息核对")]) + "\n", encoding="utf-8"
    )
    (settings.reports_dir / "all_messages.html").write_text(html_content, encoding="utf-8")
    return json_path, md_path

