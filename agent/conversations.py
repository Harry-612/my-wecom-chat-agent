from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from .config import Settings
from .db import connect
from .participants import ParticipantRegistry, Person, role_label


SHANGHAI = timezone(timedelta(hours=8))
GENERIC_TITLE_TOKENS = {"群聊", "聊天记录", "群", "记录"}
FILE_EXTENSIONS = (
    "stp", "step", "xlsx", "xls", "xlsm", "csv", "pdf", "zip", "rar", "7z",
    "ksp", "doc", "docx", "ppt", "pptx", "txt", "png", "jpg", "jpeg", "webp",
    "gif", "mp4", "mov", "mp3", "wav", "amr",
)
FILE_RE = re.compile(
    r"(?P<name>[A-Za-z0-9\u4e00-\u9fff_=（）() .\-]{1,180}\.(?:"
    + "|".join(FILE_EXTENSIONS)
    + r"))(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _json_content(value: object) -> object:
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _time_value(value: object) -> int:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return 0
    # Top-level msgtime is milliseconds; nested chatrecord msgtime is seconds.
    return number * 1000 if number and number < 10**11 else number


def _time_iso(value: object) -> str | None:
    millis = _time_value(value)
    if not millis:
        return None
    return datetime.fromtimestamp(millis / 1000, SHANGHAI).isoformat()


def _slug(value: str) -> str:
    value = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "-", value).strip("-")
    return value.casefold() or "unknown"


def _raw_text(raw: dict[str, Any]) -> str:
    msgtype = raw.get("msgtype")
    if msgtype == "text":
        return str((raw.get("text") or {}).get("content") or "")
    if msgtype == "mixed":
        values: list[str] = []
        for item in (raw.get("mixed") or {}).get("item") or []:
            if str(item.get("type") or "") == "text":
                content = _json_content(item.get("content"))
                if isinstance(content, dict):
                    values.append(str(content.get("content") or ""))
                elif content:
                    values.append(str(content))
        return " | ".join(x for x in values if x)
    if msgtype == "chatrecord":
        return str((raw.get("chatrecord") or {}).get("title") or "聊天记录")
    return ""


def _person_dict(person: Person) -> dict[str, Any]:
    return person.as_dict()


def _unique_people(people: list[Person]) -> list[Person]:
    result: list[Person] = []
    seen: set[str] = set()
    for person in people:
        if person.person_id not in seen:
            seen.add(person.person_id)
            result.append(person)
    return result


def _title_people(title: str, registry: ParticipantRegistry) -> tuple[list[Person], list[str]]:
    tokens = [x.strip() for x in re.split(r"和|与|、|,|，|&|及", title) if x.strip()]
    people: list[Person] = []
    unresolved: list[str] = []
    for token in tokens:
        if token in GENERIC_TITLE_TOKENS:
            continue
        known = registry.match_known(token)
        if known:
            people.append(known)
        else:
            inferred = registry.infer(token)
            if inferred:
                people.append(inferred)
                continue
            # A title token can be an unconfigured participant; keep it in
            # the visible review list rather than silently discarding it.
            if token and token not in unresolved:
                unresolved.append(token)
    return _unique_people(people), unresolved


def _media_for(conn: Any, msgid: str, nested_path: str | None = None) -> list[dict[str, Any]]:
    assets: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    try:
        rows = conn.execute(
            "SELECT media_type,file_path,byte_size,error,path,file_name,sdk_file_id FROM media_assets WHERE parent_msgid=?",
            (msgid,),
        ).fetchall()
        for row in rows:
            item = dict(row)
            if nested_path:
                asset_path = str(item.get("path") or "")
                normal = asset_path if asset_path.startswith("$") else "$" + ("." if asset_path else "") + asset_path
                if not (normal.startswith(nested_path) or nested_path.startswith(normal)):
                    continue
            sdk_id = str(item.get("sdk_file_id") or "")
            if sdk_id and sdk_id in seen_ids:
                continue
            if sdk_id:
                seen_ids.add(sdk_id)
            assets.append(item)
    except Exception:
        pass
    if nested_path is None:
        try:
            # 云端采集库 media_files 的主键列叫 parent_msgid（不是 msgid）。
            # 之前这里写成 msgid，列不存在导致查询报错被吞，媒体全部丢失，
            # 结果 Excel 里的尺寸重量提取不到。
            _mf_cols = {r[1] for r in conn.execute("PRAGMA table_info(media_files)").fetchall()}
            _mf_key = "parent_msgid" if "parent_msgid" in _mf_cols else "msgid"
            for row in conn.execute(
                f"SELECT media_type,file_path,byte_size,error,sdk_file_id,'' AS path,'' AS file_name"
                f" FROM media_files WHERE {_mf_key}=?",
                (msgid,),
            ).fetchall():
                item = dict(row)
                sdk_id = str(item.get("sdk_file_id") or "")
                if sdk_id and sdk_id in seen_ids:
                    continue
                if sdk_id:
                    seen_ids.add(sdk_id)
                assets.append(item)
        except Exception:
            pass
    return assets


def _file_key(value: str) -> str:
    value = value.replace("（", "(").replace("）", ")")
    value = re.sub(r"\(\d+\)", "", value)
    return re.sub(r"[\s_()\-]+", "", value).casefold()


def _file_mentions(text: str, media: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep every filename mentioned in text, including files without IDs.

    A ChatRecordFile with sdkfileid is downloaded into media. A filename that
    only appears in a quoted text has no downloadable payload in the archive;
    it remains visible as ``mentioned_only`` so the SOP can request it later.
    """
    names: list[str] = []
    for match in FILE_RE.finditer(text or ""):
        name = match.group("name").strip().strip("[]【】")
        if name and name not in names:
            names.append(name)
    by_key: dict[str, dict[str, Any]] = {}
    for asset in media:
        name = str(asset.get("file_name") or "")
        if not name and asset.get("file_path"):
            name = Path(str(asset["file_path"])).name
        if name:
            by_key.setdefault(_file_key(name), asset)
            if name not in names:
                names.append(name)
    result: list[dict[str, Any]] = []
    for name in names:
        asset = by_key.get(_file_key(name))
        if asset:
            result.append({
                "filename": name,
                "status": "downloaded" if asset.get("file_path") and not asset.get("error") else "download_error",
                "media_type": asset.get("media_type") or "file",
                "file_path": asset.get("file_path"),
                "byte_size": asset.get("byte_size"),
                "sdk_file_id": asset.get("sdk_file_id"),
            })
        else:
            result.append({
                "filename": name,
                "status": "mentioned_only",
                "media_type": "file",
                "file_path": None,
                "byte_size": None,
                "sdk_file_id": None,
                "reason": "消息内容只有文件名，当前记录没有可下载的 sdkfileid",
            })
    return result


def _sender_hint(text: str, registry: ParticipantRegistry) -> tuple[list[Person], list[str]]:
    people = registry.extract_known(text)
    unresolved = registry.extract_text_tokens(text)
    # A quoted line such as “Member0fe19(示例企业)：...” is an author hint.  It is
    # still kept as a hint because the following reply may be from another
    # participant in the forwarded record.
    return _unique_people(people), unresolved


def _explicit_speaker(text: str, registry: ParticipantRegistry) -> Person | None:
    """Read explicit speaker labels in forwarded chat records.

    WeChat exports may render either ``Member8950a(示例企业)：`` or a participant
    header such as ``示例供应商e769 8/25 14:28:51``.  The latter is a block
    label: all following items keep that speaker until another label or an
    archive-provided sender replaces it.
    """
    value = text or ""
    prefix = re.match(r"\s*[\"“']?\s*([^\n：:]{1,80})\s*[：:]", value)
    token = prefix.group(1).strip().strip('"“”\'') if prefix else ""
    # A name@company header is often followed by a date/time rather than a
    # colon.  Keep the match anchored to the start of a line to avoid treating
    # ordinary email-style text as a speaker label.
    if not token:
        label = re.match(
            r"\s*[\"“']?\s*([\u4e00-\u9fff]{2,8})@([^\s\r\n]{1,40})(?:\s+\d{1,4}/\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?)?",
            value,
        )
        if label:
            token = f"{label.group(1)}@{label.group(2)}"
    if not token:
        return None
    known = registry.match_known(token)
    if known:
        return known
    candidates = registry.extract_known(token)
    return candidates[0] if candidates else registry.infer(token)


def _direction(sender: Person, recipients: list[Person]) -> str:
    roles = {person.role for person in recipients}
    if sender.role == "employee" and "supplier" in roles:
        return "employee_to_supplier"
    if sender.role == "supplier" and "employee" in roles:
        return "supplier_to_employee"
    if sender.role == "employee" and "employee" in roles:
        return "employee_to_employee"
    return "unknown"


def _looks_like_supplier_answer(text: str) -> bool:
    """Recognize short answer turns when the archive omitted ``sender``."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return False
    answers = ("可以", "是", "是的", "有", "没有", "没有的", "好的", "嗯嗯", "稍等", "收到")
    return any(line in answers or line.startswith(answers) for line in lines)


def _looks_like_employee_request(text: str, recipients: list[Person]) -> bool:
    """Recognize a request directed at a supplier in sender-less exports."""
    if any(person.role == "supplier" for person in recipients):
        return True
    value = (text or "").strip()
    if not value:
        return False
    if value.endswith(("吗", "？", "?")):
        return True
    # Numbered requirement lists and common procurement follow-ups are strong
    # employee-side signals.  Avoid generic words such as “提供” on a supplier
    # answer by requiring a question/request phrase or a terminal field name.
    request_terms = ("缺少", "有无", "是否", "需填写", "请问", "麻烦", "请提供", "库存", "尺寸", "重量", "说明书", "参数")
    return any(term in value for term in request_terms)


def _looks_like_employee_ack(text: str) -> bool:
    value = (text or "").strip()
    return bool(value) and any(token in value for token in ("收到谢谢", "收到，", "收到谢谢", "辛苦了"))


def _role_summary(people: list[Person], registry: ParticipantRegistry) -> tuple[str, str]:
    roles = {person.role for person in people}
    order = {"employee": 0, "supplier": 1, "unknown": 2, "system": 3}
    summary = "+".join(sorted(roles or {"unknown"}, key=lambda role: order.get(role, 99)))
    return summary, registry.role_label(people)


def _message_record(
    *,
    conversation_id: str,
    source_seq: int,
    source_msgid: str,
    path: str,
    depth: int,
    msgtime: object,
    msgtype: str,
    sender: Person,
    text: str,
    people: list[Person],
    unresolved: list[str],
    media: list[dict[str, Any]],
    file_mentions: list[dict[str, Any]],
    recipients: list[Person],
    direction: str,
    channel: str,
    evidence: list[str],
    raw: object,
) -> dict[str, Any]:
    return {
        "conversation_id": conversation_id,
        "source_seq": source_seq,
        "source_msgid": source_msgid,
        "path": path,
        "depth": depth,
        "time": _time_iso(msgtime),
        "msgtime": _time_value(msgtime),
        "msgtype": msgtype or "unknown",
        "sender": _person_dict(sender),
        "recipients": [_person_dict(person) for person in recipients],
        "channel": channel,
        "channel_label": {
            "direct": "私聊",
            "group": "群聊",
            "forwarded_record": "转发聊天记录",
            "system": "系统记录",
        }.get(channel, channel),
        "direction": direction,
        "direction_label": {
            "employee_to_supplier": "公司员工 → 供应商",
            "supplier_to_employee": "供应商 → 公司员工",
            "employee_to_employee": "公司员工 → 公司员工",
            "unknown": "方向待确认",
        }.get(direction, direction),
        "evidence": evidence,
        "text": text,
        "mentioned_people": [_person_dict(person) for person in people],
        "unresolved_mentions": unresolved,
        "media": media,
        "file_mentions": file_mentions,
        "raw": raw,
    }


def _relocate_media_paths(conversations: list[dict[str, Any]], media_dir: Path) -> int:
    """Rewrite every media ``file_path`` to a path on this machine."""
    from .media_paths import relocate_media_records

    resolved = 0
    for conversation in conversations:
        for message in conversation.get("messages") or []:
            media = message.get("media")
            if isinstance(media, list):
                resolved += relocate_media_records(media, media_dir)
    return resolved


def build_conversations(settings: Settings) -> dict[str, Any]:
    registry = ParticipantRegistry.from_file(settings.participants_path)
    conn = connect(settings.db_path)
    conversations: dict[str, dict[str, Any]] = {}
    unresolved_all: set[str] = set()

    def ensure_conversation(
        conversation_id: str,
        kind: str,
        display_name: str,
        people: list[Person],
        source_msgid: str,
        source_seq: int,
    ) -> dict[str, Any]:
        item = conversations.get(conversation_id)
        if item is None:
            item = {
                "conversation_id": conversation_id,
                "kind": kind,
                "channel": {
                    "direct": "direct",
                    "group": "group",
                    "forwarded_record": "forwarded_record",
                    "system": "system",
                }.get(kind, kind),
                "channel_label": {
                    "direct": "私聊",
                    "group": "群聊",
                    "forwarded_record": "转发聊天记录",
                    "system": "系统记录",
                }.get(kind, kind),
                "display_name": display_name,
                "participants": [],
                "messages": [],
                "file_mentions": [],
                "source_msgids": [],
            }
            conversations[conversation_id] = item
        item["participants"] = [
            _person_dict(person)
            for person in _unique_people(
                [registry.resolve(x["name"]) for x in item["participants"]] + people
            )
        ]
        if source_msgid and source_msgid not in item["source_msgids"]:
            item["source_msgids"].append(source_msgid)
        return item

    # 群名注入：采集消息里只有 roomid，没有 roomname/groupname。业务要求按群名
    # （苏州水源@示例企业、示例企业&PMZV广东企盟）识别供应商与批次。从 team 库
    # supplier_groups 反查 roomid→群名，填进每条消息的 raw_json。
    room_names: dict[str, str] = {}
    try:
        team_db = Path(settings.db_path).with_name("team.db")
        if team_db.exists():
            tconn = connect(team_db)
            room_names = {
                str(r["roomid"]): str(r["group_name"] or r["supplier_name"] or "")
                for r in tconn.execute(
                    "SELECT roomid, group_name, supplier_name FROM supplier_groups"
                ).fetchall()
                if r["roomid"]
            }
            tconn.close()
    except Exception:
        room_names = {}

    rows = conn.execute("SELECT * FROM messages ORDER BY seq").fetchall()
    for row in rows:
        raw = json.loads(row["raw_json"])
        name = room_names.get(str(row["roomid"] or ""))
        if name and not (raw.get("roomname") or raw.get("groupname")):
            raw["groupname"] = name
        msgtype = str(raw.get("msgtype") or raw.get("action") or "unknown")
        msgid = str(row["msgid"])
        seq = int(row["seq"])
        outer_sender = registry.resolve(raw.get("from") or raw.get("user") or "未标注")
        recipients = raw.get("tolist") or []
        top_text = _raw_text(raw)

        if msgtype == "chatrecord":
            title = str((raw.get("chatrecord") or {}).get("title") or f"聊天记录 seq {seq}")
            conversation_id = f"record:{seq}:{_slug(title)}"
            title_people, title_unresolved = _title_people(title, registry)
            title_unknown = [Person(f"unknown:{_slug(name)}", name, "unknown") for name in title_unresolved]
            people = _unique_people([outer_sender] + title_people + title_unknown)
            unresolved_all.update(title_unresolved)
            item = ensure_conversation(conversation_id, "forwarded_record", title, people, msgid, seq)
            nested_rows = list(conn.execute(
                "SELECT * FROM nested_messages WHERE parent_msgid=?",
                (msgid,),
            ).fetchall())
            def _nested_sort_key(row: Any) -> tuple[int, int, str]:
                value = str(row["path"] or "")
                match = re.match(r"\$\.chatrecord\.item\[(\d+)\]", value)
                group_index = int(match.group(1)) if match else -1
                return group_index, int(row["msgtime"] or 0), value
            nested_rows.sort(key=_nested_sort_key)
            # Some forwarded-record items omit the SDK sender field.  Keep the
            # most recent explicit ``Name(中文名)：`` speaker in this record so
            # a continuation such as an employee's next @supplier request can
            # still be assigned a visible direction with an evidence note.
            context_speaker: Person | None = None
            context_recipients: list[Person] = []
            title_employees = [person for person in title_people if person.role == "employee"]
            last_employee_speaker: Person | None = title_employees[0] if title_employees else None
            last_supplier_speaker: Person | None = None
            # A parenthesized name is often embedded in a quoted message.  A
            # name@company header, or a populated SDK sender field, is a hard
            # block boundary; otherwise we use the visible turn-taking cues as
            # a fallback for older exports whose nested sender is empty.
            authoritative_context = False
            current_group: str | None = None
            group_suppliers: dict[str, list[Person]] = {}
            for candidate in nested_rows:
                candidate_path = str(candidate["path"] or "")
                candidate_match = re.match(r"(\$\.chatrecord\.item\[\d+\])", candidate_path)
                candidate_group = candidate_match.group(1) if candidate_match else None
                if not candidate_group:
                    continue
                candidate_text = str(candidate["text"] or "")
                candidate_at, _ = registry.extract_at_mentions(candidate_text)
                candidate_people = list(candidate_at)
                if candidate["sender"]:
                    candidate_people.append(registry.resolve(candidate["sender"]))
                candidate_explicit = _explicit_speaker(candidate_text, registry)
                if candidate_explicit:
                    candidate_people.append(candidate_explicit)
                bucket = group_suppliers.setdefault(candidate_group, [])
                for person in candidate_people:
                    if person.role == "supplier" and person.person_id not in {item.person_id for item in bucket}:
                        bucket.append(person)
            for nested in nested_rows:
                path = str(nested["path"] or "$")
                if path == "$":
                    continue
                group_match = re.match(r"(\$\.chatrecord\.item\[\d+\])", path)
                group = group_match.group(1) if group_match else None
                if group and group != current_group:
                    # Each top-level forwarded chatrecord item is its own
                    # labeled block. Do not carry a supplier identity from an
                    # earlier embedded record into the next one.
                    current_group = group
                    context_speaker = None
                    context_recipients = []
                    last_supplier_speaker = None
                    last_employee_speaker = title_employees[0] if title_employees else None
                    authoritative_context = False
                text = str(nested["text"] or "")
                mentioned, unresolved = _sender_hint(text, registry)
                at_people, at_unresolved = registry.extract_at_mentions(text)
                explicit_sender = _explicit_speaker(text, registry)
                unresolved_all.update(unresolved)
                unresolved_all.update(at_unresolved)
                raw_nested_sender = str(nested["sender"] or "").strip()
                nested_sender = registry.resolve(raw_nested_sender) if raw_nested_sender else (explicit_sender or registry.resolve("未标注"))
                unresolved_people = [Person(f"unknown:{_slug(name)}", name, "unknown") for name in (unresolved + at_unresolved)]
                speaker_inferred = False
                evidence: list[str] = []
                if raw_nested_sender:
                    context_speaker = nested_sender
                    authoritative_context = True
                    if "@" in raw_nested_sender:
                        evidence.append(f"存档发言人标签：{raw_nested_sender}")
                    else:
                        evidence.append(f"存档发言人字段：{nested_sender.display_name}")
                elif explicit_sender:
                    evidence.append(f"内容显式标注发言人：{explicit_sender.display_name}")
                    context_speaker = explicit_sender
                    # ``Name@Company`` is the rendered WeCom block label.  A
                    # ``Name(中文名)：`` prefix may instead be a quoted line,
                    # so it remains eligible for the sender-less fallback.
                    authoritative_context = bool("@" in text.splitlines()[0]) if text.splitlines() else False
                elif context_speaker:
                    if authoritative_context:
                        # The archive often omits sender fields for ChatRecord
                        # items.  A labeled block continues through text,
                        # images, and files until a new sender label appears.
                        nested_sender = context_speaker
                        speaker_inferred = True
                        evidence.append(f"沿用同一发言标签：{context_speaker.display_name}")
                    else:
                        # Older SDK snapshots omit the block label and sender.
                        # Use the nearest visible request/answer turn to keep
                        # the report useful, while recording that this is an
                        # inference rather than an SDK sender field.
                        preferred_supplier = next(
                            (person for person in reversed(context_recipients) if person.role == "supplier"),
                            last_supplier_speaker,
                        )
                        preferred_employee = last_employee_speaker or (title_employees[0] if title_employees else registry.current_user)
                        proposed = context_speaker
                        if context_speaker.role == "employee" and (
                            _looks_like_supplier_answer(text)
                            or (not text.strip() and str(nested["msgtype"] or "") in {"ChatRecordImage", "ChatRecordFile"})
                        ) and preferred_supplier:
                            proposed = preferred_supplier
                        elif context_speaker.role == "supplier" and (
                            _looks_like_employee_request(text, at_people)
                            or _looks_like_employee_ack(text)
                        ):
                            proposed = preferred_employee
                        nested_sender = proposed
                        speaker_inferred = True
                        if proposed.person_id != context_speaker.person_id:
                            evidence.append(
                                f"按同一转发记录问答轮次推断发言人：{proposed.display_name}（存档未提供 sender）"
                            )
                        else:
                            evidence.append(f"沿用同一转发记录最近发言人：{context_speaker.display_name}（存档未提供 sender）")
                        context_speaker = proposed
                elif _looks_like_employee_request(text, at_people):
                    # Before the first visible label, a supplier @mention or a
                    # numbered request is enough to identify the employee
                    # side; the following answer/media can then establish the
                    # supplier side through the turn-taking fallback.
                    nested_sender = last_employee_speaker or (title_employees[0] if title_employees else registry.current_user)
                    context_speaker = nested_sender
                    speaker_inferred = True
                    evidence.append(f"按请求内容推断发言人：{nested_sender.display_name}（存档未提供 sender）")
                elif str(nested["msgtype"] or "") == "chatrecord":
                    # A nested ChatRecord container has no sender of its own;
                    # use the employee named by the forwarded-record title as
                    # the block owner so the container itself is not left
                    # unlabeled in the report.
                    nested_sender = last_employee_speaker or (title_employees[0] if title_employees else registry.current_user)
                    context_speaker = nested_sender
                    speaker_inferred = True
                    evidence.append(f"按转发记录标题归属发言人：{nested_sender.display_name}（容器无 sender）")
                elif not text.strip() and group_suppliers.get(group):
                    # Images/files at the beginning of a sender-less block
                    # inherit the supplier identified by a later @mention in
                    # that same block.
                    nested_sender = group_suppliers[group][-1]
                    context_speaker = nested_sender
                    speaker_inferred = True
                    evidence.append(f"按同一发言段后续 @标签推断发言人：{nested_sender.display_name}（存档未提供 sender）")
                elif title_employees:
                    # A short product marker or text-only wrapper without any
                    # other identity cue belongs to the employee side named
                    # by the forwarded-record title.
                    nested_sender = last_employee_speaker or title_employees[0]
                    context_speaker = nested_sender
                    speaker_inferred = True
                    evidence.append(f"按转发记录标题推断发言人：{nested_sender.display_name}（存档未提供 sender）")
                if at_people:
                    evidence.append("@接收方命中身份目录：" + "、".join(person.display_name for person in at_people))
                    context_recipients = at_people
                if nested_sender.role == "employee":
                    last_employee_speaker = nested_sender
                elif nested_sender.role == "supplier":
                    last_supplier_speaker = nested_sender
                message_recipients = list(at_people)
                if not message_recipients:
                    if nested_sender.role == "supplier" and last_employee_speaker:
                        message_recipients = [last_employee_speaker]
                    elif nested_sender.role == "employee":
                        message_recipients = [person for person in context_recipients if person.role == "supplier"]
                    if message_recipients:
                        evidence.append(
                            "按当前发言段上下文推断接收方："
                            + "、".join(person.display_name for person in message_recipients)
                        )
                # If the archive exposes no sender, retain the inferred or
                # explicit speaker in the participant evidence rather than
                # showing only the @-mentioned recipients.
                nested_people = _unique_people(
                    mentioned + message_recipients + unresolved_people
                    + ([nested_sender] if nested["sender"] or explicit_sender or speaker_inferred else [])
                )
                direction = _direction(nested_sender, message_recipients)
                media = _media_for(conn, msgid, path)
                file_mentions = _file_mentions(text, media)
                child = _message_record(
                    conversation_id=conversation_id,
                    source_seq=seq,
                    source_msgid=msgid,
                    path=path,
                    depth=int(nested["depth"] or 0),
                    msgtime=nested["msgtime"],
                    msgtype=str(nested["msgtype"] or "unknown"),
                    sender=nested_sender,
                    text=text,
                    people=nested_people,
                    unresolved=list(dict.fromkeys(unresolved + at_unresolved)),
                    media=media,
                    file_mentions=file_mentions,
                    recipients=message_recipients,
                    direction=direction,
                channel="forwarded_record",
                    evidence=evidence,
                    raw=json.loads(nested["raw_json"]),
                )
                item["messages"].append(child)
                item["file_mentions"].extend(file_mentions)
                item["participants"] = [
                    _person_dict(person)
                    for person in _unique_people(
                        [registry.resolve(x["name"]) for x in item["participants"]]
                        + mentioned
                        + message_recipients
                        + unresolved_people
                        + ([nested_sender] if nested["sender"] or explicit_sender or speaker_inferred else [])
                    )
                ]
            continue

        if msgtype == "switch":
            conversation_id = "system:archive-actions"
            sender = registry.resolve(raw.get("user") or "系统")
            item = ensure_conversation(conversation_id, "system", "存档系统动作", [sender], msgid, seq)
            item["messages"].append(_message_record(
                conversation_id=conversation_id,
                source_seq=seq,
                source_msgid=msgid,
                path="$",
                depth=0,
                msgtime=raw.get("time") or row["msgtime"],
                msgtype=msgtype,
                sender=sender,
                text="会话切换记录",
                people=[],
                unresolved=[],
                media=[],
                file_mentions=[],
                recipients=[],
                direction="unknown",
                channel="system",
                evidence=["企业微信存档系统动作"],
                raw=raw,
            ))
            continue

        values = [raw.get("from"), *recipients]
        people = registry.people_from_values(values)
        peers = [person for person in people if person.person_id != registry.current_user.person_id]
        if not peers:
            peers = [outer_sender] if outer_sender.person_id != registry.current_user.person_id else []
        peer = peers[0] if peers else Person("unknown:unresolved", "未识别会话", "unknown")
        room_id = str(row["roomid"] or raw.get("roomid") or "").strip()
        if room_id:
            # A non-empty roomid is the archive's reliable signal for a group
            # chat. Keep supplier groups separate from private employee chats;
            # the group name may be absent, so retain the room id in the label.
            group_people = _unique_people([registry.current_user, outer_sender] + people)
            group_name = str(
                raw.get("roomname")
                or raw.get("groupname")
                or raw.get("chatname")
                or f"群聊 {room_id}"
            )
            conversation_id = f"group:{room_id}"
            item = ensure_conversation(conversation_id, "group", group_name, group_people, msgid, seq)
            mentioned, unresolved = _sender_hint(top_text, registry)
            unresolved_all.update(unresolved)
            group_media = _media_for(conn, msgid)
            group_file_mentions = _file_mentions(top_text, group_media)
            group_recipients = registry.people_from_values(recipients)
            if not group_recipients:
                group_recipients = [person for person in group_people if person.person_id != outer_sender.person_id]
            group_evidence = ["原始消息 roomid 字段，按群聊处理"]
            if group_recipients:
                group_evidence.append("按群成员/收件人字段确定沟通对象")
            item["messages"].append(_message_record(
                conversation_id=conversation_id,
                source_seq=seq,
                source_msgid=msgid,
                path="$",
                depth=0,
                msgtime=row["msgtime"] or raw.get("time"),
                msgtype=msgtype,
                sender=outer_sender,
                text=top_text,
                people=mentioned,
                unresolved=unresolved,
                media=group_media,
                file_mentions=group_file_mentions,
                recipients=group_recipients,
                direction=_direction(outer_sender, group_recipients),
                channel="group",
                evidence=group_evidence,
                raw=raw,
            ))
            item["file_mentions"].extend(group_file_mentions)
            continue

        conversation_id = f"direct:{peer.person_id}"
        item = ensure_conversation(conversation_id, "direct", peer.display_name, _unique_people([registry.current_user, peer]), msgid, seq)
        mentioned, unresolved = _sender_hint(top_text, registry)
        unresolved_all.update(unresolved)
        direct_media = _media_for(conn, msgid)
        direct_file_mentions = _file_mentions(top_text, direct_media)
        direct_recipients = registry.people_from_values(recipients)
        direct_evidence = ["原始消息 from/tolist 字段"] if direct_recipients else []
        item["messages"].append(_message_record(
            conversation_id=conversation_id,
            source_seq=seq,
            source_msgid=msgid,
            path="$",
            depth=0,
            msgtime=row["msgtime"] or raw.get("time"),
            msgtype=msgtype,
            sender=outer_sender,
            text=top_text,
            people=mentioned,
            unresolved=unresolved,
            media=direct_media,
            file_mentions=direct_file_mentions,
            recipients=direct_recipients,
            direction=_direction(outer_sender, direct_recipients),
            channel="direct",
            evidence=direct_evidence,
            raw=raw,
        ))
        item["file_mentions"].extend(direct_file_mentions)

    # Rebuild derived classification tables so changing participants.json is
    # enough to reclassify an existing archive.
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS conversations (
            conversation_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            display_name TEXT NOT NULL,
            role_summary TEXT NOT NULL,
            role_label TEXT NOT NULL,
            participants_json TEXT NOT NULL,
            source_msgids_json TEXT NOT NULL,
            first_time TEXT,
            last_time TEXT,
            message_count INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS conversation_messages (
            conversation_id TEXT NOT NULL,
            source_msgid TEXT NOT NULL,
            path TEXT NOT NULL,
            source_seq INTEGER NOT NULL,
            msgtime INTEGER,
            msgtype TEXT,
            sender_json TEXT NOT NULL,
            text TEXT,
            participants_json TEXT NOT NULL,
            unresolved_mentions_json TEXT NOT NULL,
            media_json TEXT NOT NULL,
            recipients_json TEXT NOT NULL DEFAULT '[]',
            direction TEXT NOT NULL DEFAULT 'unknown',
            evidence_json TEXT NOT NULL DEFAULT '[]',
            raw_json TEXT NOT NULL,
            PRIMARY KEY (conversation_id, source_msgid, path)
        );
        CREATE TABLE IF NOT EXISTS file_mentions (
            conversation_id TEXT NOT NULL,
            source_msgid TEXT NOT NULL,
            path TEXT NOT NULL,
            filename TEXT NOT NULL,
            status TEXT NOT NULL,
            media_type TEXT,
            file_path TEXT,
            byte_size INTEGER,
            sdk_file_id TEXT,
            reason TEXT,
            PRIMARY KEY (conversation_id, source_msgid, path, filename)
        );
        """
    )
    existing_columns = {row[1] for row in conn.execute("PRAGMA table_info(conversation_messages)")}
    for name, definition in (
        ("recipients_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("direction", "TEXT NOT NULL DEFAULT 'unknown'"),
        ("evidence_json", "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if name not in existing_columns:
            conn.execute(f"ALTER TABLE conversation_messages ADD COLUMN {name} {definition}")
    conn.execute("DELETE FROM conversation_messages")
    conn.execute("DELETE FROM conversations")
    conn.execute("DELETE FROM file_mentions")
    result_conversations: list[dict[str, Any]] = []
    for item in conversations.values():
        participants = [registry.resolve(person["name"]) for person in item["participants"]]
        summary, label = _role_summary(participants, registry)
        if item["kind"] == "system":
            summary, label = "system", "系统记录"
        item["participants"] = [_person_dict(person) for person in participants]
        # A file reference and its ChatRecordFile payload can occur in
        # different nested paths. Resolve those references against any
        # downloaded asset in the same conversation before reporting a miss.
        downloaded_by_key: dict[str, dict[str, Any]] = {}
        for message in item.get("messages", []):
            for mention in message.get("file_mentions", []):
                if mention.get("status") == "downloaded":
                    downloaded_by_key.setdefault(_file_key(str(mention.get("filename") or "")), mention)
        for message in item.get("messages", []):
            for mention in message.get("file_mentions", []):
                if mention.get("status") == "mentioned_only":
                    asset = downloaded_by_key.get(_file_key(str(mention.get("filename") or "")))
                    if asset:
                        mention.update({
                            "status": "downloaded",
                            "media_type": asset.get("media_type"),
                            "file_path": asset.get("file_path"),
                            "byte_size": asset.get("byte_size"),
                            "sdk_file_id": asset.get("sdk_file_id"),
                            "reason": None,
                        })
        dedup_files: dict[tuple[str, str], dict[str, Any]] = {}
        for mention in item.get("file_mentions", []):
            dedup_files.setdefault((mention.get("filename", ""), mention.get("status", "")), mention)
        item["file_mentions"] = list(dedup_files.values())
        item["role_summary"] = summary
        item["role_label"] = label
        item["messages"].sort(key=lambda message: (message.get("msgtime") or 0, message.get("path") or ""))
        times = [message["time"] for message in item["messages"] if message.get("time")]
        item["first_time"] = min(times) if times else None
        item["last_time"] = max(times) if times else None
        conn.execute(
            "INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                item["conversation_id"], item["kind"], item["display_name"], summary, label,
                json.dumps(item["participants"], ensure_ascii=False),
                json.dumps(item["source_msgids"], ensure_ascii=False), item["first_time"], item["last_time"],
                len(item["messages"]), int(time.time()),
            ),
        )
        for message in item["messages"]:
            conn.execute(
                "INSERT INTO conversation_messages "
                "(conversation_id,source_msgid,path,source_seq,msgtime,msgtype,sender_json,text,participants_json," 
                "unresolved_mentions_json,media_json,recipients_json,direction,evidence_json,raw_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    item["conversation_id"], message["source_msgid"], message["path"], message["source_seq"],
                    message["msgtime"], message["msgtype"], json.dumps(message["sender"], ensure_ascii=False),
                    message["text"], json.dumps(message["mentioned_people"], ensure_ascii=False),
                    json.dumps(message["unresolved_mentions"], ensure_ascii=False), json.dumps(message["media"], ensure_ascii=False),
                    json.dumps(message["recipients"], ensure_ascii=False), message["direction"],
                    json.dumps(message["evidence"], ensure_ascii=False),
                    json.dumps(message["raw"], ensure_ascii=False),
                ),
            )
            for mention in message.get("file_mentions", []):
                conn.execute(
                    "INSERT OR REPLACE INTO file_mentions VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        item["conversation_id"], message["source_msgid"], message["path"], mention.get("filename") or "",
                        mention.get("status") or "mentioned_only", mention.get("media_type"), mention.get("file_path"),
                        mention.get("byte_size"), mention.get("sdk_file_id"), mention.get("reason"),
                    ),
                )
        result_conversations.append(item)
    conn.commit()
    conn.close()

    result_conversations.sort(key=lambda item: (item.get("kind") != "direct", item.get("display_name") or ""))
    # The archive stores absolute paths of the collecting machine.  On any
    # other computer those paths are dead and probing them can block for a
    # long time, so every media path is relocated to the local media folder
    # (and cleared when the file is not available locally).
    _relocate_media_paths(result_conversations, settings.media_dir)
    result = {
        "participant_directory": registry.to_dict(),
        "unresolved_names": sorted(unresolved_all),
        "conversation_count": len(result_conversations),
        "conversations": result_conversations,
    }
    # A raw chat may contain a pasted credential. Mask it so nothing that
    # reads the conversation model publishes a live secret.
    from .redact import redact_payload, secret_values

    try:
        credentials = settings.credentials
    except Exception:
        credentials = {}
    secrets = secret_values(credentials, settings.data_home)
    return redact_payload(result, secrets) if secrets else result

