"""One-click refresh: pull the newest archive and rebuild every report.

The workbench "刷新" button calls this so the operator never has to remember
to run a second .cmd file: refresh means "sync from the cloud, then rebuild
the 13-step report", not "re-read the local file".

A module-level lock keeps two concurrent clicks from running the pipeline
twice; the second caller waits for the first and gets its result.
"""

from __future__ import annotations

import threading
from typing import Any

from .config import Settings

_LOCK = threading.Lock()
_LAST: dict[str, Any] = {}


def _cloud_configured(settings: Settings) -> bool:
    cfg = settings.credentials.get("cloud_server") or {}
    return bool(cfg.get("ssh_password") and str(cfg.get("public_ip") or cfg.get("host") or "").strip())


def _has_read_endpoint(settings: Settings) -> bool:
    import os

    cfg = settings.credentials.get("cloud_server") or {}
    return bool(cfg.get("read_url") or os.environ.get("ARCHIVE_READ_URL"))


def refresh(
    settings: Settings,
    *,
    with_media: bool = False,
    progress: Any = None,
) -> dict[str, Any]:
    """Rebuild everything, reporting each stage through ``progress(stage, text)``.

    Stage reporting matters because a refresh can take 10s or 3min depending on
    how much is new; without it the UI can only say "working" and looks stuck.
    """

    def note(stage: str, text: str) -> None:
        if progress is None:
            return
        try:
            progress(stage, text)
        except Exception:
            pass

    """Sync the archive and rebuild all report artifacts.

    The read-only HTTP endpoint is preferred whenever it is configured: it
    transfers ~1 MB (the database) instead of mirroring every media file over
    SSH, which is what made a refresh feel like a hang.

    Returns a small summary the UI can show (data cutoff, message count...).
    Errors are raised to the caller so the UI can display them instead of
    silently showing stale data.
    """
    from .process import build_report, write_report
    from .report_xlsx import write_message_xlsx
    from .server_sync import sync_from_read_endpoint, sync_from_server
    from .sop_engine import build_sop_run
    from .sop_output import write_run_outputs

    # Short timeout: waiting three minutes for a stuck previous run looks like
    # a freeze, so fail fast and let the operator retry.
    if not _LOCK.acquire(timeout=10):
        raise RuntimeError("上一次同步还没结束，请稍后重试")
    try:
        note("syncing", "正在拉取云端最新聊天数据")
        if _has_read_endpoint(settings):
            sync_result = sync_from_read_endpoint(settings, fetch_media=with_media)
        elif _cloud_configured(settings):
            sync_result = sync_from_server(settings)
        else:
            raise RuntimeError("未配置云端只读接口（cloud_server.read_url）或云服务器凭据")

        note("report", "正在重建会话与消息报告")
        report = build_report(settings)
        write_report(settings, report)
        write_message_xlsx(report, settings.reports_dir)
        note("ai", "正在做 13 步与证据判断（首次较慢，之后走缓存）")
        run = build_sop_run(settings, classification=report, progress=progress)
        note("writing", "正在写入报告文件")
        write_run_outputs(settings, run)

        # 待办算完就推到云端，省得每次手工导
        push = _push_todos(settings, run)

        summary = {
            "ok": True,
            "sync_mode": sync_result.get("mode"),
            "messages_inserted": sync_result.get("messages_inserted"),
            "nested_merged": sync_result.get("nested_merged"),
            "media_deferred": sync_result.get("media_deferred"),
            "data_cutoff": run.get("data_cutoff"),
            "message_count": run.get("message_count"),
            "conversation_count": run.get("conversation_count"),
            "gate_count": len(run.get("gates") or []),
            "pending_gate_count": (run.get("summary") or {}).get("pending_gate_count"),
            "generated_at": run.get("generated_at"),
            "todos_pushed": push,
        }
        _LAST.clear()
        _LAST.update(summary)
        return summary
    finally:
        _LOCK.release()


def _push_todos(settings: Settings, run: dict[str, Any]) -> dict[str, Any]:
    """把本次算出的待办推到云端团队系统。

    云端没有 sop 引擎，待办在本地算完再推上去。没配云端地址就跳过，
    失败也不影响本地报告生成。
    """
    import json as _json
    import urllib.request as _req

    cfg = (settings.credentials.get("team") or {})
    url = str(cfg.get("url") or "").rstrip("/")
    user = str(cfg.get("admin_user") or "")
    password = str(cfg.get("admin_pass") or "")
    if not (url and user and password):
        return {"skipped": "未配置 team.url / admin_user / admin_pass"}

    # 与 sop_engine 相同的删除清单与岗位映射，保证本地看到的和云端一致
    drop = (
        "说明书待确认", "认证待确认", "图片合规待确认", "命名/归档规则待确认",
        "供应商追问待发送", "价格/费用待财务确认", "网盘上传待确认",
        "产品链接待确认", "ops_notice 待发送",
    )
    dev_kw = ("国家/区域与平台", "供应商中文全称")
    ops_kw = ("库存", "补货")
    import re as _re

    def decide(title: str, detail: str) -> str:
        text = f"{title} {detail}"
        if any(k in text for k in dev_kw):
            return "developer"
        if any(k in text for k in ops_kw):
            if _re.search(r"(低于|小于)\s*50|无补货计划|暂无补货", text):
                return "operations"
        return "data"

    items = []
    for g in run.get("gates") or []:
        title = str(g.get("title") or "")
        if any(d in title for d in drop):
            continue
        detail = str(g.get("detail") or "")
        items.append({
            "batch_id": g.get("batch_id") or "",
            "sku": g.get("sku") or "",
            "role": decide(title, detail),
            "title": title,
            "detail": detail,
            "evidence": g.get("evidence") or [],
            "source": f"gate:{g.get('gate_id')}",
        })
    if not items:
        return {"skipped": "没有待推送的待办"}

    # 直连，绕开系统代理
    opener = _req.build_opener(_req.ProxyHandler({}))

    def call(path: str, payload: dict | None, token: str = "") -> dict:
        data = _json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Cookie"] = "team_token=" + token
        req = _req.Request(url + path, data=data, headers=headers,
                           method="POST" if data else "GET")
        with opener.open(req, timeout=60) as resp:
            body = _json.loads(resp.read().decode("utf-8"))
            raw = resp.headers.get("Set-Cookie") or ""
            for part in raw.split(";"):
                name, _, value = part.strip().partition("=")
                if name == "team_token" and value:
                    body["_token"] = value
            return body

    try:
        login = call("/api/login", {"username": user, "password": password})
        token = login.get("_token")
        if not token:
            return {"ok": False, "error": login.get("error") or "登录云端失败"}
        result = call("/api/admin/import_todos", {"items": items}, token)
        return {"ok": bool(result.get("ok")), "imported": result.get("imported")}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:120]}


def last_refresh() -> dict[str, Any]:
    return dict(_LAST)
