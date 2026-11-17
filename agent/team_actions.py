"""智能体的受限改动：只允许改待办，且每改一次都留痕。

设计取舍：不追求「什么都能改」，只开放待办的三项（状态、归属、备注）。
规则改动暂不落地（云端没有规则文件），先记录成建议，避免改错无处回滚。

模型在回答末尾输出一段：

    <action>{"op": "set_todo_status", "id": 12, "status": "done"}</action>

服务端解析、执行、写入 changes 表，然后把这段从回答里去掉，返回执行结果。
"""

from __future__ import annotations

import json
import re
from typing import Any

ACTION_RE = re.compile(r"<action>\s*(\{.*?\})\s*</action>", re.S)

ALLOWED_OPS = {
    "set_todo_status": {"id", "status"},
    "set_todo_role": {"id", "role"},
    "set_todo_note": {"id", "note"},
    "update_todo": {"id", "detail"},
    "add_upload": {"id", "name", "path", "content"},
}

FIELD_LABELS = {
    "status": "状态",
    "role": "负责岗位",
    "note": "备注",
    "detail": "待办说明",
    "upload": "上传",
}

VALUE_LABELS = {
    "open": "待处理",
    "done": "已处理",
    "rejected": "有问题",
    "developer": "开发",
    "operations": "运营",
    "data": "数据",
}


def parse(answer: str) -> tuple[str, list[dict[str, Any]]]:
    """把回答拆成「正文」和「动作列表」。解析失败的动作直接丢弃。"""
    actions: list[dict[str, Any]] = []
    for match in ACTION_RE.finditer(answer or ""):
        try:
            payload = json.loads(match.group(1))
        except ValueError:
            continue
        op = str(payload.get("op") or "")
        if op in ALLOWED_OPS and ALLOWED_OPS[op].issubset(payload.keys()):
            actions.append(payload)
    cleaned = ACTION_RE.sub("", answer or "").strip()
    return cleaned, actions


def apply(store: Any, user: dict[str, Any], feedback_id: int, actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """逐条执行动作并写改动记录。返回给前端展示的结果列表。"""
    results: list[dict[str, Any]] = []
    for payload in actions:
        op = payload["op"]
        try:
            todo_id = int(payload["id"])
        except (TypeError, ValueError):
            results.append({"ok": False, "text": "待办编号不对，未执行"})
            continue

        # 取改动前的值，便于记录旧值
        before = None
        for item in store.todos_for(None, "all"):
            if item["id"] == todo_id:
                before = item
                break
        if before is None:
            results.append({"ok": False, "text": f"找不到第 {todo_id} 条待办"})
            continue

        if op == "set_todo_status":
            new_value = str(payload["status"])
            if new_value not in ("open", "done", "rejected"):
                results.append({"ok": False, "text": "状态值不合法"})
                continue
            store.set_todo_status(todo_id, new_value, user["display_name"], before.get("note") or "")
            field, old_value = "status", str(before.get("status") or "")

        elif op == "set_todo_role":
            new_value = str(payload["role"])
            if new_value not in ("developer", "operations", "data"):
                results.append({"ok": False, "text": "岗位值不合法"})
                continue
            if not store.set_todo_role(todo_id, new_value):
                results.append({"ok": False, "text": "改岗位失败"})
                continue
            field, old_value = "role", str(before.get("role") or "")

        elif op == "set_todo_note":
            new_value = str(payload["note"])[:500]
            store.set_todo_note(todo_id, new_value)
            field, old_value = "note", str(before.get("note") or "")

        elif op == "update_todo":
            new_value = str(payload["detail"])[:2000]
            store.set_todo_detail(todo_id, new_value)
            field, old_value = "detail", str(before.get("detail") or "")

        else:  # add_upload
            name = str(payload.get("name") or "")
            path = str(payload.get("path") or "")
            content = str(payload.get("content") or "")
            new_value = f"上传文件：{name}"
            if path:
                new_value += f"\n路径：{path}"
            if content:
                new_value += f"\n内容：{content}"
            store.set_todo_note(todo_id, new_value)
            field, old_value = "upload", "（无）"

        store.add_change(
            user_id=user["id"],
            feedback_id=feedback_id,
            kind="todo",
            target=f"{before.get('batch_id') or ''} {before.get('title') or ''}".strip()[:120],
            field=FIELD_LABELS.get(field, field),
            old_value=VALUE_LABELS.get(old_value, old_value),
            new_value=VALUE_LABELS.get(new_value, new_value),
            path=f"待办 #{todo_id}",
        )
        results.append({
            "ok": True,
            "text": f"已把「{before.get('title')}」的{FIELD_LABELS.get(field, field)}"
                    f"从「{VALUE_LABELS.get(old_value, old_value)}」改为「{VALUE_LABELS.get(new_value, new_value)}」",
        })
    return results
