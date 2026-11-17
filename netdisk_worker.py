"""网盘归档执行器：把整理流程生成的归档清单，安全地落到「示例企业」网盘。

运行模式（由 credentials.netdisk.write_policy 决定）：
- read_only_until_confirmed（当前）：连接网盘、逐项校验目标路径、生成执行报告，
  **不写入任何文件**。报告展示给负责人，确认后把 write_policy 改为 confirmed 再跑，才会真正上传。
- confirmed：真正执行复制。

上报云端：执行结果回报团队系统（把「网盘上传待确认」待办标记为已处理并留痕）。
没有配 team 上报地址时只打印本地报告。

用法：
    python netdisk_worker.py              # 按 write_policy 执行
    python netdisk_worker.py --report     # 只生成报告不写入（覆盖 policy，强制只读）
"""

from __future__ import annotations

from agent.local_paths import state_home

import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent.config import load_settings  # noqa: E402
from agent.netdisk_ota import apply_manifest, build_manifest, ensure_connection  # noqa: E402

REPORT_DIR = state_home() / "reports"


def _post_report(settings: Any, payload: dict[str, Any]) -> str:
    """把执行结果回报给团队系统，返回回报状态描述。"""
    cfg = (settings.credentials.get("team") or {})
    base = str(cfg.get("url") or "").rstrip("/")
    user = str(cfg.get("admin_user") or "")
    password = str(cfg.get("admin_pass") or "")
    if not (base and user and password):
        return "未配置 team 上报地址，结果仅在本地报告"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(path: str, payload: dict | None):
        headers = {"Content-Type": "application/json"}
        req = urllib.request.Request(base + path, data=json.dumps(payload).encode("utf-8") if payload else None,
                                     headers=headers, method="POST" if payload else "GET")
        with opener.open(req, timeout=30) as resp:
            raw = resp.headers.get("Set-Cookie") or ""
            body = json.loads(resp.read().decode("utf-8"))
            for part in raw.split(";"):
                name, _, value = part.strip().partition("=")
                if name == "team_token" and value:
                    body["_token"] = value
            return body

    try:
        login = call("/api/login", {"username": user, "password": password})
        token = login.get("_token")
        if not token:
            return "云端登录失败，未回报"
        headers = {"Content-Type": "application/json", "Cookie": "team_token=" + token}
        req = urllib.request.Request(base + "/api/agent/report",
                                     data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        with opener.open(req, timeout=30) as resp:
            json.loads(resp.read().decode("utf-8"))
        return "已回报云端（待办标记完成 + 改动留痕）"
    except Exception as exc:  # noqa: BLE001
        return f"回报失败：{str(exc)[:120]}"


def poll_once(settings: Any) -> int:
    """轮询云端：领网盘归档任务 + 员工凭据，执行上传，回报。返回处理数。"""
    policy = str((settings.credentials.get("netdisk") or {}).get("write_policy") or "read_only_until_confirmed")
    confirmed = policy == "confirmed"
    cfg = (settings.credentials.get("team") or {})
    base = str(cfg.get("url") or "").rstrip("/")
    worker_token = str(cfg.get("worker_token") or os.environ.get("WORKER_TOKEN") or "")
    if not (base and worker_token):
        print("轮询未配置：需要 team.url 和 team.worker_token")
        return 0
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # 服务端把 /api/agent/poll 实现在 do_POST 分支里（领取任务会销毁一次性凭据，
    # 属有副作用操作，用 POST 才符合语义）。此处若用 GET 会落到 do_GET 的 404 兜底。
    req = urllib.request.Request(
        base + "/api/agent/poll",
        data=b"{}",
        headers={"X-Worker-Token": worker_token, "Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tasks = data.get("tasks") or []
    if not tasks:
        # 留一行心跳：能证明计划任务确实在按期执行，而不是静默死掉
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] poll ok, 无待领取任务")
        return 0

    run_path = settings.reports_dir / "sop_run.json"
    run = json.loads(run_path.read_text(encoding="utf-8")) if run_path.exists() else {}
    manifest = build_manifest(run, "\\192.0.2.42\\示例企业")
    pending = [i for i in manifest if i.get("status") == "planned"]

    import ctypes
    for task in tasks:
        todo = task.get("todo") or {}
        creds = task.get("netdisk_credentials") or {}
        by = creds.get("by") or "员工"
        print(f"领取任务：待办 #{todo.get('id')} {todo.get('title')}（凭据来自 {by}）")
        if not confirmed:
            print(f"  当前 write_policy={policy}，只读模式：不写入，只输出清单摘要回报")
            summary = f"收到 {by} 的网盘凭据，但当前 write_policy={policy}，未执行上传。清单 {len(pending)} 项已生成。"
            _report(settings, {"kind": "netdisk_poll_readonly", "todo_title": "网盘上传待确认", "summary": summary})
            continue
        # 用员工凭据连网盘（Windows SMB）：临时建立连接
        remote = f"\\\\192.0.2.42\\示例企业"
        code = ctypes.windll.mpr.WNetAddConnection2W  # 简化：复用 netdisk_auth.connect 更稳
        from agent.netdisk_auth import connect as _connect
        conn = _connect({"username": creds.get("username"), "password": creds.get("password"),
                         "host": "192.0.2.42", "share": "示例企业"})
        if not conn.get("connected"):
            msg = f"员工 {by} 的网盘凭据连接失败：{conn.get('error')}"
            print("  " + msg)
            _report(settings, {"kind": "netdisk_poll_failed", "todo_title": "网盘上传待确认", "summary": msg})
            continue
        copied = skipped = failed = 0
        for start in range(0, len(pending), 20):
            chunk = pending[start:start + 20]
            result = apply_manifest(chunk, confirm_write=True)
            copied += result.get("copied", 0)
            skipped += result.get("skipped", 0)
            failed += result.get("failed", 0)
        summary = f"使用 {by} 的网盘账号完成归档：新增 {copied}，跳过 {skipped}，失败 {failed}"
        print("  " + summary)
        _report(settings, {"kind": "netdisk_poll_done", "todo_title": "网盘上传待确认", "summary": summary,
                           "copied": copied, "skipped": skipped, "failed": failed})
    return len(tasks)


def _report(settings: Any, payload: dict[str, Any]) -> None:
    """执行器回报（带登录态）。

    服务端 `/api/agent/report` 只有 kind=netdisk_batch_acceptance 分支认
    X-Worker-Token；其余 kind 走 `_require()`，没有 team_token cookie 直接
    401「请先登录」。所以这里不能只带 token，否则会出现「文件已归档成功、
    但对应待办没被标记完成」的静默割裂。复用 _post_report 的登录 + 回报逻辑。
    待服务端给该分支补上 worker token 判定后，可改回纯 token 认证。
    """
    print("  " + str(_post_report(settings, payload)))


def main() -> int:
    # 用 review_only 加载：本执行器只做「按 sop_run.json 清单把本地文件复制到网盘」，
    # 全程不读 archive.db（netdisk_ota / netdisk_auth 里都没有 sqlite 调用）。
    # 严格模式会强制要求归档库存在，而本地那 52MB 只是云端主库的旧快照，
    # 留着纯占空间，所以这里放松校验。
    settings = load_settings(review_only=True)
    if "--poll" in sys.argv:
        return poll_once(settings)
    force_report_only = "--report" in sys.argv
    # --test <文件夹名>：把全部归档放进网盘独立测试文件夹，确认后再上正式目录
    test_folder = ""
    if "--test" in sys.argv:
        idx = sys.argv.index("--test")
        test_folder = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else "归档测试"

    policy = str((settings.credentials.get("netdisk") or {}).get("write_policy") or "read_only_until_confirmed")
    confirmed = (policy == "confirmed") and not force_report_only

    run_path = settings.reports_dir / "sop_run.json"
    if not run_path.exists():
        print("没有整理报告（reports/sop_run.json），先跑一遍整理流程")
        return 1
    run = json.loads(run_path.read_text(encoding="utf-8"))

    if force_report_only:
        confirmed = False

    print("=== 连接网盘 ===")
    auth = ensure_connection()
    if not auth.get("connected"):
        # 1219 = 已有同服务器连接（凭据不同），仍可按只读继续校验
        if auth.get("error") and "1219" not in str(auth.get("error")):
            print("网盘连接失败：", auth.get("error"))
            return 1
        print("提示：", auth.get("error"), "（继续只读校验）")
    root = "\\\\{}\\{}".format(auth.get("host") or "192.0.2.42", auth.get("share") or "示例企业")
    if test_folder:
        # 独立测试文件夹：挂在共享根，与正式目录完全分开
        root = root.rstrip("\\") + "\\" + test_folder
        print("已连接（测试模式，全部写入）：", root)
    else:
        print("已连接：", root)

    print("=== 构建归档清单 ===")
    manifest = build_manifest(run, root)
    pending = [i for i in manifest if i.get("status") == "planned"]
    print(f"清单共 {len(manifest)} 项，其中待处理 {len(pending)} 项")

    if not confirmed:
        # 只读模式：逐项检查目标路径（存在性/权限），不写
        print("=== 只读校验（write_policy=%s，不写入）===" % policy)
        check = apply_manifest(pending, confirm_write=False)
        issues = [i for i in (check.get("items") or []) if i.get("error")]
        report = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mode": "read_only",
            "policy": policy,
            "total": len(manifest),
            "pending": len(pending),
            "issues": issues[:20],
            "note": "当前为只读模式，未写入网盘。确认清单无误后，把 credentials.netdisk.write_policy 改为 confirmed 再运行即真正上传。",
        }
        out = REPORT_DIR / "netdisk_report.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"校验完成：{len(pending)} 项待上传，{len(issues)} 项有问题。报告：{out}")
        print("（本次未写入网盘。确认后把 write_policy 改为 confirmed 即可上传。）")

        status = _post_report(settings, {
            "kind": "netdisk_readonly_check",
            "todo_title": "网盘上传待确认",
            "summary": f"归档清单 {len(pending)} 项已校验（只读模式，未上传）。报告：{out.name}",
        })
        print("云端回报：", status)
        return 0

    print("=== 正式上传（write_policy=confirmed）===")
    copied = skipped = failed = 0
    batch = 20
    for start in range(0, len(pending), batch):
        chunk = pending[start:start + batch]
        result = apply_manifest(chunk, confirm_write=True)
        copied += result.get("copied", 0)
        skipped += result.get("skipped", 0)
        failed += result.get("failed", 0)
        print(f"  进度 {min(start + batch, len(pending))}/{len(pending)}：新增 {copied} 跳过 {skipped} 失败 {failed}")

    summary = f"网盘归档完成：新增 {copied}，跳过 {skipped}，失败 {failed}"
    print(summary)
    # 按批次汇总验收数据：AI 干完活，请人工验收
    by_batch: dict[str, dict[str, Any]] = {}
    for item in manifest:
        bid = str(item.get("batch_id") or "未标注")
        agg = by_batch.setdefault(bid, {"batch_id": bid, "sku_count": 0, "file_count": 0, "issues": []})
        if item.get("status") in ("copied", "skipped"):
            agg["file_count"] += 1
    seen_sku = set()
    for item in manifest:
        key = (item.get("batch_id"), item.get("sku"))
        if item.get("sku") and key not in seen_sku:
            seen_sku.add(key)
            if item.get("batch_id") in by_batch:
                by_batch[item["batch_id"]]["sku_count"] += 1
    for item in manifest:
        bid = str(item.get("batch_id") or "未标注")
        for issue in item.get("issues") or []:
            if bid in by_batch and len(by_batch[bid]["issues"]) < 30:
                by_batch[bid]["issues"].append(f"{item.get('sku') or ''}: {issue}")
    status = _post_report(settings, {
        "kind": "netdisk_upload_done",
        "todo_title": "网盘上传待确认",
        "summary": summary,
        "copied": copied, "skipped": skipped, "failed": failed,
    })
    # 验收数据上报（batches 数组 → 云端 acceptances 表 → 验收工作台）
    _report(settings, {"kind": "netdisk_batch_acceptance", "batches": list(by_batch.values())})
    print("云端回报：", status)
    return 0 if failed == 0 else 2


def _ensure_stdio() -> None:
    """计划任务用 pythonw.exe 启动时没有控制台，sys.stdout/stderr 为 None，
    任何 print 都会抛异常、整个轮询直接失败。这里兜底指向日志文件，
    顺带留下可追溯的执行记录（该任务此前完全没有日志，出问题只能靠猜）。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_dir = state_home() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"netdisk_worker_{time.strftime('%Y%m%d')}.log"
    stream = open(log_path, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


if __name__ == "__main__":
    _ensure_stdio()
    sys.exit(main())
