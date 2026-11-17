"""Track new archive records in the locally isolated workbench."""
import json
import ipaddress
import logging
import sqlite3
import threading
import time
from contextlib import closing

from .sop_extract import extract_batch_declarations
from .team_messages import _text_of


def archive_sequence(db_path):
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            row = db.execute("SELECT value FROM sync_state WHERE key='last_seq'").fetchone()
            return int(row[0]) if row else 0
    except (sqlite3.Error, ValueError):
        return 0


# Error meanings are from the installed pyweworkfinance 1.1 SDK.
SDK_DIAGNOSES = {
    10000: "企微拒绝了请求参数，请核对会话存档配置。",
    10001: "企微 SDK 网络请求失败，请核对采集器到企微的网络或代理连接。",
    10002: "企微 SDK 无法解析响应，请核对 SDK 版本和网络返回内容。",
    10003: "企微 SDK 报告系统错误，采集器会重试。",
    10004: "企微 SDK 报告密钥错误，请核对会话存档密钥。",
    10005: "企微 SDK 无法识别附件标识，请核对对应的存档记录。",
    10006: "企微消息解密失败，请核对这条消息密钥版本对应的 RSA 私钥。",
    10007: "企微 SDK 找不到与消息版本匹配的私钥，请核对 RSA 私钥版本。",
    10008: "企微 SDK 无法解析加密密钥，请核对消息版本和存档密钥。",
    10009: "企微拒绝了出口 IP，请核对会话内容存档的可信 IP 设置。",
    10010: "企微报告请求的数据已过期，需从已有归档或备份恢复。",
    10011: "企微 SDK 报告证书错误，请核对 HTTPS 连接和证书。",
    301042: "企微已拒绝当前出口。请企业管理员在会话内容存档的可信 IP 设置中追加本机出口地址。",
}
STAGE_DIAGNOSES = {
    "configuration": "无法读取会话存档配置，请核对配置文件、企业 ID 和存档 Secret。",
    "private_key": "采集器无法读取 RSA 私钥，请核对私钥文件、格式和挂载权限。",
    "sdk_load": "采集镜像无法加载企微 SDK，请核对镜像内的 SDK 依赖。",
    "sdk_init": "企微 SDK 初始化失败，请核对会话存档配置和 SDK 运行环境。",
    "pull": "本轮拉取消息失败，采集器将从已保存的断点重试。",
    "decrypt": "存档消息解密失败，请核对和该消息版本匹配的 RSA 私钥。",
    "storage": "无法读写本机归档，请检查数据目录的权限、空间和数据库状态。",
}


def collector_status(settings):
    path = settings.reports_dir / "collector-status.json"
    result = dict(state="unconfigured", checked_at=None, code=None, last_success_at=None,
                  next_retry_at=None, pending_media=None, message="尚未收到采集器回执，当前显示本机已归档资料。")
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        stamp = int(stored["checked_at"])
        state = stored["state"]
        if state not in {"connected", "partial", "error"}:
            raise ValueError("unrecognized collector state")
    except FileNotFoundError:
        return result
    except (OSError, ValueError, TypeError, KeyError):
        result.update(state="error", message="无法读取本机采集回执，请核对采集容器和 reports 目录。")
        return result

    code = stored.get("code")
    result.update(state=state, checked_at=stamp, code=code if type(code) is int else None)
    for field in ("last_success_at", "next_retry_at", "pending_media"):
        value = stored.get(field)
        if type(value) is int and value >= 0:
            result[field] = value
    if state in {"connected", "partial"}:
        result.update(last_success_at=stamp, last_seq=stored.get("last_seq"), inserted=stored.get("inserted"))
    if time.time() - stamp > 600:
        result.update(state="stale", next_retry_at=None, message="超过十分钟未收到本轮采集回执，请检查采集容器的运行状态。")
    elif state == "connected":
        result["message"] = "企微会话存档拉取成功。"
    elif state == "partial":
        result["message"] = f"企微消息已同步，{result['pending_media'] or 0} 个附件等待自动重试。"
    else:
        result["message"] = (SDK_DIAGNOSES.get(result["code"]) or STAGE_DIAGNOSES.get(stored.get("stage"))
                             or "本轮采集失败，请核对采集容器日志。")
        if result["code"] == 301042 and isinstance(stored.get("reported_egress_ip"), str):
            try:
                address = ipaddress.ip_address(stored["reported_egress_ip"])
            except ValueError:
                pass
            else:
                result["message"] = f"企微报告本机出口为 {address}。请企业管理员将此地址追加到会话内容存档的可信 IP。"
    return result


def refresh_stock_gate(settings, store, batch_id):
    from .batch_evidence import build_batch_evidence
    try:
        zero = build_batch_evidence(settings, store, batch_id).get("zero_stock_skus", [])
    except ValueError:
        # Pre-registry and unassigned tasks still use the existing stock snapshot.
        return
    if zero:
        registered = store.zero_stock_batch(batch_id)
        if not registered or set(zero) - set(registered.get("skus") or []):
            store.register_zero_stock(batch_id, zero)


def index_new_archive(settings, store):
    from .batch_evidence_sources import developers, discover_batch_files
    with closing(sqlite3.connect(settings.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        state = dict(db.execute("SELECT key,value FROM sync_state WHERE key IN "
                                "('last_seq','live_start_seq','media_revision')"))
        if "last_seq" not in state:
            return
        high = int(state["last_seq"])
        revision = int(state.get("media_revision", 0))
        with store._conn() as team:
            team.execute("CREATE TABLE IF NOT EXISTS local_archive_index (id INTEGER PRIMARY KEY, seq INTEGER NOT NULL)")
            if "media_revision" not in {r[1] for r in team.execute("PRAGMA table_info(local_archive_index)")}:
                team.execute("ALTER TABLE local_archive_index ADD COLUMN media_revision INTEGER NOT NULL DEFAULT -1")
            # Preserve curated historical registrations. Only index new WeCom sequences.
            baseline = int(state.get("live_start_seq", high))
            team.execute("INSERT OR IGNORE INTO local_archive_index VALUES(1,?,?)", (baseline, -1))
            last, indexed_revision = team.execute("SELECT seq,media_revision FROM local_archive_index WHERE id=1").fetchone()
        if last >= high and indexed_revision == revision:
            return
        devs = developers(settings)
        for low in range(last, high, 1000):
            end = min(low + 1000, high)
            rows = db.execute("""SELECT raw_json,roomid,msgtime,from_user FROM messages
                              WHERE seq>? AND seq<=? AND roomid<>'' ORDER BY seq""", (low, end))
            entries = [{"text": _text_of(raw), "roomid": room, "msgtime": stamp}
                       for raw, room, stamp, sender in rows if (sender or "").casefold() in devs]
            store.upsert_batch_registry(extract_batch_declarations(entries))
            discover_batch_files(settings, store, low, end)
        with store._conn() as team:
            batch_ids = [r[0] for r in team.execute("SELECT batch_id FROM batch_registry")]
        for batch_id in batch_ids:
            refresh_stock_gate(settings, store, batch_id)
        with store._conn() as team:
            team.execute("UPDATE local_archive_index SET seq=?,media_revision=? WHERE id=1", (high, revision))


def start_archive_index(settings, store):
    def worker():
        while True:
            try:
                index_new_archive(settings, store)
            except (OSError, ValueError, sqlite3.Error, ImportError) as exc:
                logging.warning("Archive index will retry (%s)", type(exc).__name__)
            time.sleep(15)
    threading.Thread(target=worker, name="archive-index", daemon=True).start()
