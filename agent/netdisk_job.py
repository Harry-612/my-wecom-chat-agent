"""把媒体归档到网盘：后台执行 + 进度可查。

296 个文件、几百 MB，同步执行会让请求挂住。这里和同步任务一样放到后台线程，
前端轮询 /api/netdisk/status 看进度。

写入网盘属于外部动作，必须由人点「归档到网盘」触发；接口要求 confirm=true。
"""

from __future__ import annotations

import json
import threading
import time
import traceback
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()

STATE: dict[str, Any] = {
    "running": False,
    "done": 0,
    "total": 0,
    "copied": 0,
    "skipped": 0,
    "failed": 0,
    "message": "",
    "error": "",
    "started_at": 0.0,
    "finished_at": 0.0,
}


def snapshot() -> dict[str, Any]:
    with _LOCK:
        return dict(STATE)


def _set(**kwargs: Any) -> None:
    with _LOCK:
        STATE.update(kwargs)


def start_apply(settings: Any) -> tuple[bool, str]:
    with _LOCK:
        if STATE.get("running"):
            return False, "已经在归档中，请稍候"
        STATE.update({
            "running": True, "done": 0, "total": 0, "copied": 0, "skipped": 0,
            "failed": 0, "message": "准备归档", "error": "",
            "started_at": time.time(), "finished_at": 0.0,
        })
    threading.Thread(target=_run, args=(settings,), daemon=True).start()
    return True, "已开始归档"


def _run(settings: Any) -> None:
    from .netdisk_ota import apply_manifest, ensure_connection
    from .team_store import Store

    try:
        run_path = settings.reports_dir / "sop_run.json"
        run = json.loads(run_path.read_text(encoding="utf-8"))
        store = Store(settings.data_home / "data" / "team.db")
        manifest = store.allowed_stock_rows((run.get("netdisk") or {}).get("manifest") or [])
        if not manifest:
            _set(running=False, message="没有待归档的文件", finished_at=time.time())
            return

        total = len(manifest)
        _set(total=total, message=f"正在连接网盘（共 {total} 个文件）")
        auth = ensure_connection()
        if not auth.get("connected"):
            _set(running=False, message="网盘连接失败", error=auth.get("error") or "", finished_at=time.time())
            return

        # 分批推进，让前端能看到进度而不是一直 0。
        batch_size = 20
        copied = skipped = failed = 0
        updated: list[dict[str, Any]] = []
        for start in range(0, total, batch_size):
            chunk = store.allowed_stock_rows(manifest[start:start + batch_size])
            if not chunk:
                continue
            result = apply_manifest(chunk, confirm_write=True)
            copied += result.get("copied", 0)
            skipped += result.get("skipped", 0)
            failed += result.get("failed", 0)
            updated.extend(result.get("items") or [])
            _set(
                done=min(start + batch_size, total),
                copied=copied, skipped=skipped, failed=failed,
                message=f"已处理 {min(start + batch_size, total)}/{total} 个文件",
            )

        # 把每条的最新状态写回报告，避免下次重复判断。
        status_by_key = {(i.get("source"), i.get("target")): i.get("status") for i in updated}
        for item in manifest:
            key = (item.get("source"), item.get("target"))
            if key in status_by_key:
                item["status"] = status_by_key[key]
        run["netdisk"] = {**(run.get("netdisk") or {}), "manifest": manifest,
                          "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        tmp = run_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(run, ensure_ascii=False), encoding="utf-8")
        tmp.replace(run_path)

        _set(
            running=False, finished_at=time.time(),
            message=f"归档完成：新增 {copied}，已存在跳过 {skipped}，失败 {failed}",
        )
    except Exception as exc:  # noqa: BLE001
        _set(running=False, message=f"归档失败：{exc}", error=traceback.format_exc(limit=3),
             finished_at=time.time())
