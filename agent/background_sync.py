"""Run the sync+rebuild in a background thread.

Opening the workbench used to block until the whole refresh finished, so the
page stayed blank for one to three minutes and looked broken.  The page now
opens immediately and this module drives the refresh in the background while
the UI shows progress.
"""

from __future__ import annotations

import threading
import time
import traceback
from typing import Any

_LOCK = threading.Lock()

# Shared with the HTTP handler so ``/api/sync/status`` can report progress.
STATE: dict[str, Any] = {
    "running": False,
    "stage": "idle",
    "message": "",
    "started_at": 0.0,
    "finished_at": 0.0,
    "error": "",
    "result": {},
}


def snapshot() -> dict[str, Any]:
    with _LOCK:
        return dict(STATE)


def _set(**kwargs: Any) -> None:
    with _LOCK:
        STATE.update(kwargs)


def start_sync(settings: Any) -> tuple[bool, str]:
    """Start a background refresh. Returns (started, message)."""
    with _LOCK:
        if STATE.get("running"):
            return False, "已经在同步中，请稍候"
        STATE.update({
            "running": True,
            "stage": "syncing",
            "message": "正在拉取云端最新数据",
            "started_at": time.time(),
            "finished_at": 0.0,
            "error": "",
            "result": {},
        })
    thread = threading.Thread(target=_run, args=(settings,), daemon=True)
    thread.start()
    return True, "已开始同步"


def _run(settings: Any) -> None:
    from .refresh import refresh

    def progress(stage: str, text: str) -> None:
        _set(stage=stage, message=text)

    try:
        _set(stage="syncing", message="正在拉取云端最新聊天数据")
        result = refresh(settings, progress=progress)
        _set(
            running=False,
            stage="done",
            message="同步完成",
            finished_at=time.time(),
            result={
                "message_count": result.get("message_count"),
                "data_cutoff": result.get("data_cutoff"),
                "pending_gate_count": result.get("pending_gate_count"),
            },
        )
    except Exception as exc:  # noqa: BLE001 - surface any failure to the UI
        _set(
            running=False,
            stage="failed",
            message=str(exc),  # 前端统一加「同步失败：」前缀，避免重复两次
            finished_at=time.time(),
            error=traceback.format_exc(limit=3),
        )
