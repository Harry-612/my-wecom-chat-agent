"""云端自算：拉聊天 → 跑 13 步 → 过滤 → 写进团队系统的待办表。

这是「全自动」的落点：不再依赖本地机器推送，云端每小时自己跑一遍。
定时任务见 deploy/wecom-regen.timer。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

# 与本地 refresh 保持同一份删除清单与岗位映射，避免两边口径不一致
# 云端待办丢弃清单：**这些步骤由 AI 自动完成，不是人做的待办**（2026-11-11 用户明确）。
# 命名/归档、说明书、认证、图片合规、产品链接、网盘上传都属于自动化环节，
# 结果通过「AI 自动化」窗口展示给人员看，不再生成待办刷屏。
# 模板/示例批次不进待办：SOP 文档里的示例编号（XXX20261102、FAJH20260819 等），
# 或明显不是真实批次的（TEST 开头）。真实批次都有供应商缩写 + 日期。
EXAMPLE_BATCH_PREFIXES = ("XXX", "TEST", "FAJH20260819")

DROP_PATTERNS = (
    "说明书待确认", "认证待确认", "图片合规待确认", "命名/归档规则待确认",
    "供应商追问待发送", "价格/费用待财务确认", "网盘上传待确认",
    "产品链接待确认", "ops_notice 待发送",
)
DEV_KEYWORDS = ("国家/区域与平台", "供应商中文全称", "收款账号", "合作/收款")
OPS_KEYWORDS = ("库存", "补货")

# 跨批次的全局阻断问题：同一件事不该在每个批次上重复出现一条。
# 原本这里放「网盘权限未开通」，2026-11-05 用户要求删除该待办（云端本来就进不了
# 内网，上传由内网执行器完成），生成处也已一并移除，这里留空结构备用。
GLOBAL_BLOCKERS: set[str] = set()


def decide_role(title: str, detail: str) -> str:
    """决定这条待办落到哪个岗位。

    注意：这里只做「待办侧」的粗分类，与 roles.gate_target_role 是两套口径，
    历史上因此打过架。规则尽量少、且只在明确需要运营裁决时才给运营——
    库存低但还没补货计划时，该由数据组去群里问供应商，不是运营的活。
    """
    text = f"{title} {detail}"
    if any(k in text for k in DEV_KEYWORDS):
        return "developer"
    if any(k in text for k in OPS_KEYWORDS):
        # 只有「补货也不足 / 供应商不配合」才升级到运营裁决。
        # 原来用「低于 50」当条件，把「先向供应商要补货计划」也判成运营，是错的。
        if re.search(r"运营(决定|决策|确认)|要不要(现在)?整理|是否需要整理", text):
            return "operations"
    return "data"


def build_items(run: dict[str, Any], keep_send_batches: set[str] | None = None) -> list[dict[str, Any]]:
    """生成云端待办。keep_send_batches 里的批次保留「发送」类待办（自动发送失败时降级为人工发送）。"""
    keep_send = keep_send_batches or set()
    # batch_id → roomid 映射：待办要挂到具体群上，才能按群组织界面
    roomid_by_batch = {
        str(b.get("batch_id") or ""): str(b.get("roomid") or "")
        for b in run.get("batches") or []
    }
    items: list[dict[str, Any]] = []
    # 全局性阻断问题（不是某个批次特有的）只留一条，否则 37 个批次各来一条，
    # 员工要反复确认同一件事。命中过的标题记在这里。
    global_blockers: set[str] = set()
    # 同一个 SKU 会出现在很多批次里（实测 F6004 在 34 个批次各生成一条价格变动
    # 待办）。同类合并成一条，附上「另涉及 N 个批次」。
    price_index: dict[str, dict[str, Any]] = {}
    for gate in run.get("gates") or []:
        title = str(gate.get("title") or "")
        is_send = "发送" in title
        if is_send:
            # 自动发送成功的不进待办；失败的保留，草稿全文在 detail 里给人复制
            if str(gate.get("batch_id") or "") not in keep_send:
                continue
        elif any(p in title for p in DROP_PATTERNS):
            continue
        elif str(gate.get("batch_id") or "").upper().startswith(EXAMPLE_BATCH_PREFIXES):
            # 模板示例批次，不是真实批次
            continue
        if title in GLOBAL_BLOCKERS:
            if title in global_blockers:
                continue
            global_blockers.add(title)
        if "价格变动提醒" in title:
            dup = price_index.get(title)
            if dup is not None:
                dup["_dup"] = int(dup.get("_dup") or 0) + 1
                continue
        detail = str(gate.get("detail") or "")
        roomid = roomid_by_batch.get(str(gate.get("batch_id") or ""), "")
        # 无群归属的待办：默认保留（活要做，不能因为群没建就看不见），
        # 前端标「未建群」；追问草稿没有群可去问，所以不生成草稿。
        # 设 AGENT_STRICT_GROUP=1 切到严格模式：无群待办直接不生成，界面只留有群的。
        strict_group = os.environ.get("AGENT_STRICT_GROUP") == "1"
        if not roomid and strict_group:
            continue
        item = {
            "batch_id": gate.get("batch_id") or "",
            "roomid": roomid,
            "orphan": not roomid,
            "sku": gate.get("sku") or "",
            "role": decide_role(title, detail),
            "title": title,
            "detail": detail,
            "evidence": gate.get("evidence") or [],
            "source": f"gate:{gate.get('gate_id')}",
        }
        items.append(item)
        if "价格变动提醒" in title:
            price_index[title] = item
    # 合并完毕后，把「另涉及 N 个批次」写回 detail，避免信息丢失
    for entry in price_index.values():
        extra = int(entry.get("_dup") or 0)
        if extra:
            entry["detail"] = (
                str(entry.get("detail") or "")
                + f"\n\n（该 SKU 在另外 {extra} 个批次中也出现，已合并为一条）"
            )
        entry.pop("_dup", None)
    return items


def auto_send_questions(settings: Any, run: dict[str, Any], store: Store) -> dict[str, Any]:
    """把供应商追问按数据整理要求自动发到对应群（用户授权的自动模式）。

    防重发：outbound_log 表按 question_id 记录，发过的不再发。
    安全边界：仅发 inspect_group 确认为外部客户群的 roomid；发送前后均留痕。
    """
    import sqlite3

    from .wecom_outbound import WeComOutboundClient

    cfg = (settings.credentials.get("wecom_outbound") or {})
    if not (cfg.get("enabled") and cfg.get("allow_send")):
        return {"skipped": "outbound 未开启（allow_send=False）"}
    if os.environ.get("WECOM_ALLOW_SEND") != "1":
        return {"skipped": "当前运行环境未开启外发"}

    db_path = settings.data_home / "data" / "team.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS outbound_log ("
        "question_id TEXT PRIMARY KEY, batch_id TEXT, roomid TEXT,"
        "errcode INTEGER, errmsg TEXT, sent_at TEXT)"
    )
    conn.commit()
    # 只有成功（errcode=0）的才算发过；失败的下次 regen 自动重试
    sent = conn.execute("SELECT question_id FROM outbound_log WHERE errcode = 0").fetchall()
    sent_ids = {r[0] for r in sent}

    client = WeComOutboundClient(settings.credentials)
    # 发送能力未启用时直接退出：下面每批都会先调 inspect_group 判断群类型，
    # 那是真实的企微 API 调用，一样会被可信 IP 拦掉（60020），
    # 结果就是每小时白打 300 多次失败请求、日志刷满、还拖慢自算。
    # 这里前置判定，让「转人工」模式干净跳过。
    if not client.send_enabled:
        # manual_all：必须显式告知调用方「整批转人工」。否则 regen 里的 keep_send 为空，
        # build_items 会把所有 title 含「发送」的 gate 全部过滤掉，
        # 人工侧就一条待办都没有、草稿也没地方复制（这个回归踩过一次）。
        return {"skipped": "自动发送未启用（send_enabled=False），已转人工复制发送", "manual_all": True}
    groups = {"sent": 0, "skipped": 0, "failed": 0, "errors": []}

    for batch in run.get("batches") or []:
        if store.zero_stock_blocked(str(batch.get("batch_id") or "")):
            continue
        questions = batch.get("questions") or []
        roomid = str(batch.get("roomid") or "").strip()
        supplier = str(batch.get("supplier_code") or "").strip()
        if not questions or not roomid or not supplier:
            continue
        fresh = [q for q in questions if str(q.get("question_id") or "") not in sent_ids]
        if not fresh:
            groups["skipped"] += len(questions)
            continue
        # 草稿：按数据整理要求拼接（与追问待办同一来源）
        lines = []
        for q in fresh:
            label = str(q.get("field_label") or q.get("field") or "")
            body = str(q.get("question") or "").strip()
            if body:
                lines.append(f"【{label}】{body}" if label else body)
        content = ("您好，以下信息请协助补充确认，谢谢：\n\n" + "\n\n".join(lines))[:1800]

        try:
            identity = client.inspect_group(roomid)
            result = client.send_customer_group_text(
                identity=identity,
                content=content,
                supplier_code=supplier,
                human_confirmed=True,  # 用户已授权：按数据整理要求自动发送
            )
            errcode = int(result.get("errcode") or 0)
        except Exception as exc:  # noqa: BLE001
            errcode = -1
            groups["failed"] += len(fresh)
            groups["errors"].append(f"{batch.get('batch_id')}: {str(exc)[:100]}")
            for q in fresh:
                conn.execute(
                    "INSERT OR REPLACE INTO outbound_log VALUES (?,?,?,?,?,?)",
                    (str(q.get("question_id") or ""), batch.get("batch_id"), roomid, -1, str(exc)[:200], time.strftime("%Y-%m-%d %H:%M:%S")),
                )
            conn.commit()
            continue

        for q in fresh:
            conn.execute(
                "INSERT OR REPLACE INTO outbound_log VALUES (?,?,?,?,?,?)",
                (str(q.get("question_id") or ""), batch.get("batch_id"), roomid, errcode, str(result.get("errmsg") or "")[:200], time.strftime("%Y-%m-%d %H:%M:%S")),
            )
            store.add_change(
                user_id=1, feedback_id=None, kind="send",
                target=f"{batch.get('batch_id') or ''} 供应商追问",
                field="自动发送",
                old_value="草稿", new_value=f"已发送到群（errcode={errcode}）",
                path=f"roomid={roomid} 供应商={supplier}",
            )
        if errcode == 0:
            groups["sent"] += len(fresh)
        else:
            groups["failed"] += len(fresh)
            groups["errors"].append(f"{batch.get('batch_id')}: errcode={errcode} {result.get('errmsg')}")
        conn.commit()

    conn.close()
    return groups


def regen(settings: Any, *, use_ai: bool = False) -> dict[str, Any]:
    """跑一遍并落库。use_ai=False 时只走模板，几秒到两分钟。"""
    import os

    from .process import build_report
    from .sop_engine import build_sop_run
    from .team_store import Store

    started = time.time()
    store = Store(settings.data_home / "data" / "team.db")
    if not use_ai:
        # 定时任务默认关模型：441 条待办逐条调模型在 2 核机器上要数分钟且不稳定
        os.environ["AGENT_NO_AI_EVIDENCE"] = "1"

    # 增量判重：消息没变就不重算。
    # 同步每 5 秒触发一次本函数，而一次全量重算要 5-8 秒——不判重就会首尾相接
    # 一直跑满 CPU。这里用 messages 的最大 seq 当水位线，没动就直接返回。
    marker = settings.data_home / "data" / ".regen_seq"
    cur_seq = 0
    try:
        import sqlite3 as _sq

        _conn = _sq.connect(str(settings.db_path))
        # 只认真实消息的 seq：演练/模拟数据用的是 900000+ 的独立区间，
        # 它们会把 MAX(seq) 抬到真实消息之上，导致水位线永远追不上、
        # 每轮都判「没有新消息」而跳过重算（2026-11-09 实测卡在 930001）。
        cur_seq = int(_conn.execute(
            "SELECT MAX(seq) FROM messages WHERE seq < 900000").fetchone()[0] or 0)
        _conn.close()
    except Exception:
        cur_seq = 0
    if cur_seq:
        # A human decision can release a batch without a new archive message.
        decided_count = sum(r["decision"] != "pending" for r in store.zero_stock_batches())
        watermark = f"stock-v1:{cur_seq}:{decided_count}"
        try:
            last_marker = marker.read_text(encoding="utf-8").strip()
        except OSError:
            last_marker = ""
        if watermark == last_marker:
            # 消息没变也要跑一次预审：新文件可能已到、但消息 seq 未变；
            # 预审本身有 mtime 增量，不会重复审。
            try:
                from .preaudit import preaudit_intake as _pa

                _pa(settings)
            except Exception:
                pass
            return {"ok": True, "skipped": True, "reason": "no new messages", "seq": cur_seq}

    # 消息窗口不能只取 200 条：一天下来群里几百条消息很正常，
    # 只读最近 200 条会把更早的批次整条漏掉（实测 30 个批次只算出 5 个）。
    # 2000 条约能覆盖上百个批次，内存和耗时都可接受。
    # 内存 1.6G 的小机器：2000 条消息 + 全量分析会把内存打满触发 swap 抖动（整机卡），
    # 降到 600 条；批次覆盖靠 regen 的水位线与增量，不依赖一次读全量。
    report = build_report(settings, limit=600)
    run = build_sop_run(settings, classification=report)


    # ── 预审资料整理群（2026-11-16 用户要求）──────────────────────────────
    # 开发/数据人员在资料整理群发的资料，不等批次被 @ 声明就先审好，
    # 等数据人员拉 01 进群并 @ 之后，批次一建立就能直接展示「AI 已审核资料」。
    # 每轮限流 60 个新文件，避免一次审几千张把机器打满。
    def _preaudit_intake() -> None:
        # 资料整理群/运营部群：从所有含「编号：」的声明消息所在群取（这些就是整理群）
        try:
            _c = _sq2.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=10)
            _ids = [r[0] for r in _c.execute(
                "SELECT DISTINCT roomid FROM messages WHERE raw_json LIKE '%编号：%'"
                " OR raw_json LIKE '%编号:%'"
            )]
            _c.close()
        except Exception:
            _ids = []
        if not _ids:
            return
        _marks = ",".join("?" * len(_ids))
        try:
            _c2 = _sq2.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=10)
            _c2.row_factory = _sq2.Row
            _cands = _c2.execute(
                "SELECT mf.file_path, mf.file_name, m.msgtime FROM media_files mf"
                " JOIN messages m ON mf.parent_msgid = m.msgid"
                f" WHERE m.roomid IN ({_marks}) AND (mf.error IS NULL OR mf.error = '')"
                " ORDER BY m.msgtime DESC LIMIT 400",
                tuple(_ids),
            ).fetchall()
            _c2.close()
        except Exception:
            return
        _client = None
        try:
            from .llm_proxy import ProxyClient as _PC

            _client = _PC.from_settings(settings)
        except Exception:
            _client = None
        _done = 0
        for _r in _cands:
            if _done >= 60:
                break
            _p = str(_r["file_path"] or "")
            if not _p or not Path(_p).exists():
                continue
            _nm = str(_r["file_name"] or "") or Path(_p).name
            try:
                _st = Path(_p).stat()
                _sig = (int(_st.st_mtime), _st.st_size)
            except Exception:
                continue
            # 增量：审过且文件没变 → 跳过
            try:
                _tc = _sq2.connect(str(settings.db_path.parent / "team.db"), timeout=10)
                _row = _tc.execute(
                    "SELECT mtime, size FROM intake_audit WHERE file_path = ?", (_p,)
                ).fetchone()
                _tc.close()
            except Exception:
                _row = None
            if _row and int(_row[0]) == _sig[0] and int(_row[1]) == _sig[1]:
                continue
            _kind = _kind_of(_nm, "")
            _res: dict = {}
            try:
                if _kind == "archive":
                    _members = audit_archive(_p, client=_client, reports_dir=settings.reports_dir)
                    _last = _members[-1] if _members else {}
                    _res = {"status": "pass" if _members else "review",
                            "kind": "archive", "issues": [f"包内 {len(_members)} 个文件"],
                            "actions": []}
                else:
                    _res = audit_one(Path(_p).read_bytes(), _nm, media_type="",
                                     client=_client, reports_dir=settings.reports_dir)
            except Exception:
                continue
            # AI 整理文件（合格直接用/不合格改/表格不动）
            _final, _ast = _p, "keep"
            if _kind == "image" and _res.get("status") in ("pass", "fail"):
                try:
                    from .image_process import normalize_product_image as _norm

                    _d2, _m2 = _norm(Path(_p).read_bytes(), name=_nm)
                    if _m2.get("ok") and not _m2.get("skipped") and "已合规" not in " ".join(_m2.get("changes") or []):
                        _adir = Path(settings.data_home) / "data" / "ai_ready" / "_intake"
                        _adir.mkdir(parents=True, exist_ok=True)
                        _out = _adir / (Path(_nm).stem + "-ai.jpg")
                        _out.write_bytes(_d2)
                        _final, _ast = str(_out), "fixed"
                except Exception:
                    pass
            try:
                _tc2 = _sq2.connect(str(settings.db_path.parent / "team.db"), timeout=15)
                _tc2.execute(
                    "INSERT OR REPLACE INTO intake_audit"
                    " (file_path, name, kind, status, issues, actions, width, height, mtime, size,"
                    "  ai_final, ai_status, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (_p, _nm, str(_res.get("kind") or _kind), str(_res.get("status") or ""),
                     _json.dumps(_res.get("issues") or [], ensure_ascii=False),
                     _json.dumps(_res.get("actions") or [], ensure_ascii=False),
                     int(_res.get("width") or 0), int(_res.get("height") or 0),
                     _sig[0], _sig[1], _final, _ast,
                     time.strftime("%Y-%m-%d %H:%M:%S")),
                )
                _tc2.commit()
                _tc2.close()
                _done += 1
            except Exception:
                pass
        if _done:
            print(f"[regen] 预审资料整理群 {_done} 个新文件")

    try:
        from .preaudit import preaudit_intake as _pa2

        _pa2(settings)
    except Exception as _exc_pre:
        print("[regen] 预审跳过:", str(_exc_pre)[:120])

    # 登记供应商群档案（一群一供应商）。群名先留空，等客户群接口可用后自动补；
    # 在此之前前端用供应商名兜底显示，不会露出 roomid 乱码。
    for batch in run.get("batches") or []:
        roomid = str(batch.get("roomid") or "").strip()
        if not roomid:
            continue
        # 内部工作群不登记进供应商群列表：开发在内部群发批次分配消息时，
        # 那个群不该出现在「供应商群」里。
        if batch.get("internal_group"):
            continue
        # source_time 可能是时间字符串而非秒级整数，转换失败就退回 0。
        # 早期版本把 int() 放在 try 里直接包住 upsert，一旦类型不符整条被跳过，
        # 表现为「群档案永远是 0 条」而日志毫无异常——排查了半天。
        try:
            last_ts = int(batch.get("source_time") or 0)
        except (TypeError, ValueError):
            last_ts = 0
        store.upsert_group(
            roomid=roomid,
            supplier_code=str(batch.get("supplier_code") or ""),
            supplier_name=str(batch.get("supplier_name") or ""),
            source="auto",
            last_msg_at=last_ts,
        )
    # 图内中文检测（后台跑，每轮最多 6 张，结果进缓存供页面直接读）
    try:
        from .image_zh import detect_batch
        from .model_gateway import TokenHubClient, load_tokenhub_config

        _client = TokenHubClient(load_tokenhub_config(settings.credentials))
        _paths: list[str] = []
        import sqlite3 as _sq2

        _c = _sq2.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=10)
        for _r in _c.execute(
            "SELECT mf.file_path FROM media_files mf JOIN messages m ON mf.parent_msgid = m.msgid"
            " WHERE mf.media_type = 'image' AND (mf.error IS NULL OR mf.error = '')"
            " ORDER BY m.msgtime DESC LIMIT 40"
        ):
            _paths.append(str(_r[0]))
        _c.close()
        if _paths:
            detect_batch(_paths, _client, settings.reports_dir, limit=6)
        # 全量文件审核：每个批次的每个附件（含压缩包内文件）逐个审一遍。
        # 结果写进 batch_registry.file_audit（JSON），面板「AI 已审核资料」直接读。
        # 用户 2026-11-13 要求：不能指望人一张张看，系统必须对每个文件都给结论。
        try:
            from .file_audit import audit_one, audit_archive, _kind_of
            import json as _json

            _audit_client = _client  # 复用上面的 model 客户端（可能为 None）
            # 强制全量审核开关：AGENT_FORCE_AUDIT=1 时才逐批全量（日常一律增量）
            _force_full_audit = os.environ.get("AGENT_FORCE_AUDIT", "") == "1"

            def _audit_batch(_bid: str, _code: str) -> None:
                # 文件来源双通道（2026-11-13）：
                # ① 供应商缩写 → 供应商群（已拉群的批次）
                # ② 资料整理群归属文件（_intake_files_for_batch：按「最近声明」归属，
                #    覆盖**未拉群就被 @01 声明的新批次**——声明后自动开始整理，无需等拉群）
                from .report_draft import _supplier_rooms, _intake_files_for_batch

                _team_db = settings.db_path.parent / "team.db"
                _rooms = _supplier_rooms(_team_db, _code) if _code else set()
                _c6 = _sq2.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=10)
                _files = []
                _seen_paths: set[str] = set()
                if _rooms:
                    _marks = ",".join("?" * len(_rooms))
                    for _r in _c6.execute(
                        f"SELECT mf.file_path, mf.media_type, mf.file_name FROM media_files mf"
                        f" JOIN messages m ON mf.parent_msgid = m.msgid"
                        f" WHERE m.roomid IN ({_marks}) AND (mf.error IS NULL OR mf.error = '')",
                        tuple(_rooms),
                    ):
                        _fp = str(_r[0])
                        if _fp in _seen_paths:
                            continue
                        _seen_paths.add(_fp)
                        _files.append({"path": _fp, "media_type": str(_r[1] or ""), "name": str(_r[2] or "")})
                # ② 资料整理群归属文件（新批次/未拉群批次的主要来源）
                for _f in _intake_files_for_batch(settings.db_path, _bid):
                    _fp = str(_f.get("path") or "")
                    if not _fp or _fp in _seen_paths:
                        continue
                    if not Path(_fp).exists():
                        continue
                    _seen_paths.add(_fp)
                    _files.append({"path": _fp, "media_type": "", "name": str(_f.get("name") or "")})
                _c6.close()
                if not _files:
                    print(f"[regen] 批次 {_bid} 无可审核文件（code={_code}）")
                    return
                # ── 批次级增量（2026-11-16 用户：只做最近增量，不跑全量）──
                # 该批次的文件集合没变、且每个文件 mtime+size 都没变 → 整批跳过，
                # 连 stat 都不做全量比对。日常 regen 只处理「真有新文件」的批次，
                # 内存峰值只出现在那一个批次上（几百 MB 内可控）。
                if not _force_full_audit:
                    try:
                        _prev_row = _sq2.connect(f"file:{_team_db}?mode=ro", uri=True, timeout=10)
                        _prev_row.row_factory = _sq2.Row
                        _pr = _prev_row.execute(
                            "SELECT file_audit FROM batch_registry WHERE batch_id = ?", (_bid,)
                        ).fetchone()
                        _prev_row.close()
                        _old_audit = _json.loads(str(_pr["file_audit"] or "[]")) if _pr else []
                    except Exception:
                        _old_audit = []
                    _old_map = {str(a.get("file_path") or ""): a for a in _old_audit if a.get("file_path")}
                    _cur_paths = [str(f["path"]) for f in _files]
                    _unchanged = (
                        len(_old_map) >= len(_cur_paths)
                        and all(_p in _old_map for _p in _cur_paths)
                    )
                    if _unchanged:
                        try:
                            for _p in _cur_paths:
                                _st = Path(_p).stat()
                                _oa = _old_map[_p]
                                if int(_oa.get("mtime") or 0) != int(_st.st_mtime) or int(_oa.get("size") or 0) != _st.st_size:
                                    _unchanged = False
                                    break
                        except Exception:
                            _unchanged = False
                    if _unchanged:
                        print(f"[regen] 批次 {_bid} 文件无变化，跳过审核（增量）")
                        return
                _results = []
                # AI 整理文件集（2026-11-16 用户规则）：
                #   原始合格 → 直接用原始文件（不重复处理）
                #   原始不合格 → 只改这一个（处理版落到 data/ai_ready/<批次>/）
                #   表格/截图 → 不处理，直接用
                #   后续补料 → 下一轮审核自动追加进这个集合，成为完整的 AI 整理文件
                _ai_files: list[dict] = []
                _ai_dir = Path(settings.data_home) / "data" / "ai_ready" / _bid
                # 增量：读上次的审核结论，文件 mtime+size 没变就直接复用（不重审）。
                # 否则每轮 regen 都把几百张图重扫一遍，CPU 打满、网页超时（2026-11-16 事故根因）。
                _prev: dict[str, dict] = {}
                try:
                    _pr = _sq2.connect(f"file:{_team_db}?mode=ro", uri=True, timeout=10)
                    _pr.row_factory = _sq2.Row
                    _row = _pr.execute(
                        "SELECT file_audit, ai_files FROM batch_registry WHERE batch_id = ?", (_bid,)
                    ).fetchone()
                    _pr.close()
                    if _row:
                        for _a in _json.loads(str(_row["file_audit"] or "[]")):
                            _k = str(_a.get("file_path") or "")
                            if _k:
                                _prev[_k] = _a
                        for _af in _json.loads(str(_row["ai_files"] or "[]")):
                            _k2 = str(_af.get("original") or "")
                            if _k2:
                                _ai_files.append(_af)
                except Exception:
                    _prev = {}
                for _f in _files:
                    _p = _f["path"]
                    _nm = _f["name"] or _p.split("/")[-1]
                    if not Path(_p).exists():
                        continue
                    _kind = _kind_of(_nm, _f["media_type"])
                    if _kind == "archive":
                        # 包级增量：包文件没变就复用上次整包展开的结论（否则每轮解压+重扫
                        # 包内几百张图 → CPU 打满，2026-11-16 事故根因之一）
                        _prev_members = [
                            _a for _a in _prev.values()
                            if _a.get("archive_path") == _p
                        ]
                        try:
                            _ast = Path(_p).stat()
                            _a_sig = (int(_ast.st_mtime), _ast.st_size)
                        except Exception:
                            _a_sig = None
                        if _prev_members and _a_sig and _prev_members[0].get("archive_mtime") == _a_sig[0] \
                                and _prev_members[0].get("archive_size") == _a_sig[1]:
                            _results.extend(_prev_members)
                            print(f"[regen]   包未变，复用 {len(_prev_members)} 条：{_nm[:24]}")
                            continue
                        _members = audit_archive(_p, client=_audit_client, reports_dir=settings.reports_dir)
                        for _m in _members:
                            _m["archive_path"] = _p
                            if _a_sig:
                                _m["archive_mtime"] = _a_sig[0]
                                _m["archive_size"] = _a_sig[1]
                        _results.extend(_members)
                    else:
                        try:
                            # 预审优先：资料整理群已提前审过且文件没变 → 直接用
                            _ia = None
                            try:
                                _tc3 = _sq2.connect(f"file:{_team_db}?mode=ro", uri=True, timeout=10)
                                _tc3.row_factory = _sq2.Row
                                _ia = _tc3.execute(
                                    "SELECT status, kind, issues, actions, width, height, ai_final, ai_status,"
                                    " mtime, size FROM intake_audit WHERE file_path = ?", (_p,)
                                ).fetchone()
                                _tc3.close()
                            except Exception:
                                _ia = None
                            if _ia:
                                try:
                                    _st3 = Path(_p).stat()
                                    if int(_ia["mtime"]) == int(_st3.st_mtime) and int(_ia["size"]) == _st3.st_size:
                                        _rr = {
                                            "name": _nm, "file_path": _p,
                                            "kind": str(_ia["kind"] or ""), "status": str(_ia["status"] or ""),
                                            "issues": _json.loads(str(_ia["issues"] or "[]")),
                                            "actions": _json.loads(str(_ia["actions"] or "[]")),
                                            "width": int(_ia["width"] or 0), "height": int(_ia["height"] or 0),
                                            "mtime": int(_ia["mtime"]), "size": int(_ia["size"]),
                                        }
                                        _results.append(_rr)
                                        _af2 = str(_ia["ai_final"] or "")
                                        if _af2:
                                            _ai_files.append({
                                                "name": _nm, "original": _p, "final": _af2,
                                                "status": str(_ia["ai_status"] or "keep"),
                                                "kind": str(_ia["kind"] or ""),
                                            })
                                        continue
                                except Exception:
                                    pass
                            _prev_a = _prev.get(_p)
                            if _prev_a:
                                _st = Path(_p).stat()
                                if (_prev_a.get("mtime") == int(_st.st_mtime)
                                        and _prev_a.get("size") == _st.st_size):
                                    # 文件没变：复用上次结论，不再重审、不重复处理
                                    _results.append(_prev_a)
                                    continue
                            _data = Path(_p).read_bytes()
                            _r = audit_one(_data, _nm, media_type=_f["media_type"],
                                           client=_audit_client, reports_dir=settings.reports_dir)
                            try:
                                _st2 = Path(_p).stat()
                                _r["mtime"] = int(_st2.st_mtime)
                                _r["size"] = _st2.st_size
                            except Exception:
                                pass
                            _r["name"] = _nm
                            _r["file_path"] = _p      # 面板按这个匹配
                            _results.append(_r)
                            # 产出 AI 整理文件：合格直接引用原图，不合格写出处理版
                            _kind = str(_r.get("kind") or "")
                            _final = _p
                            _st = "keep"
                            if _kind == "image" and _r.get("status") in ("fail", "pass"):
                                try:
                                    from .image_process import normalize_product_image as _norm

                                    _d2, _m2 = _norm(_data, name=_nm)
                                    if _m2.get("ok") and not _m2.get("skipped"):
                                        _changes = " ".join(_m2.get("changes") or [])
                                        if "已合规" not in _changes:
                                            _ai_dir.mkdir(parents=True, exist_ok=True)
                                            _out = _ai_dir / (Path(_nm).stem + "-ai.jpg")
                                            _out.write_bytes(_d2)
                                            _final = str(_out)
                                            _st = "fixed"
                                except Exception:
                                    pass
                            _ai_files.append({"name": _nm, "original": _p, "final": _final,
                                              "status": _st, "kind": _kind})
                        except Exception:
                            pass
                # 写进 batch_registry.file_audit
                try:
                    _c7 = _sq2.connect(str(settings.db_path.parent / "team.db"), timeout=10)
                    _c7.execute(
                        "UPDATE batch_registry SET file_audit = ?, ai_files = ? WHERE batch_id = ?",
                        (_json.dumps(_results, ensure_ascii=False),
                         _json.dumps(_ai_files, ensure_ascii=False), _bid),
                    )
                    _c7.commit()
                    _c7.close()
                except Exception:
                    pass
                print(f"[regen] 批次 {_bid} 全量审核 {len(_results)} 个文件")

            _batch_ids = [(str(b.get("batch_id") or ""), str(b.get("supplier_code") or ""))
                          for b in (run.get("batches") or []) if b.get("batch_id")]
            for _bid, _code in _batch_ids:
                _audit_batch(_bid, _code)
        except Exception as _exc_audit:  # noqa: BLE001
            print("[regen] 全量审核跳过:", str(_exc_audit)[:160])

        # 认证覆盖 AI 识别（后台跑，每轮最多 2 份，结果进缓存供页面直接读）
        try:
            from .doc_check import check_cert_coverage_ai_cached

            _certs = []
            _c4 = _sq2.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=10)
            for _r in _c4.execute(
                "SELECT mf.file_path FROM media_files mf JOIN messages m ON mf.parent_msgid = m.msgid"
                " WHERE mf.file_path LIKE '%.pdf' AND (mf.error IS NULL OR mf.error = '')"
                " ORDER BY m.msgtime DESC LIMIT 12"
            ):
                _certs.append(str(_r[0]))
            _c4.close()
            # 取该批次的第一个 SKU 做覆盖判断
            for _cp in _certs[:2]:
                _sku_guess = ""
                try:
                    import sqlite3 as _sq4

                    _c5 = _sq4.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=5)
                    for _r in _c5.execute(
                        "SELECT sku FROM todos WHERE sku != '' ORDER BY id DESC LIMIT 1"
                    ):
                        _sku_guess = str(_r[0] or "")
                    _c5.close()
                except Exception:
                    pass
                if _sku_guess:
                    check_cert_coverage_ai_cached(_cp, _sku_guess, _client, settings.reports_dir)
        except Exception as _exc3:  # noqa: BLE001
            print("[regen] 认证 AI 识别跳过:", str(_exc3)[:120])

        # 跨源同款比对：按群分组，每组以第一张为基准比 2 张（成本可控）
        try:
            from .image_same import check_same_sku

            _by_room: dict[str, list[str]] = {}
            _c3 = _sq2.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=10)
            for _r in _c3.execute(
                "SELECT m.roomid, mf.file_path FROM media_files mf JOIN messages m ON mf.parent_msgid = m.msgid"
                " WHERE mf.media_type = 'image' AND (mf.error IS NULL OR mf.error = '')"
                " ORDER BY m.msgtime DESC LIMIT 60"
            ):
                _by_room.setdefault(str(_r[0]), []).append(str(_r[1]))
            _c3.close()
            for _rid, _ps in list(_by_room.items())[:20]:
                if len(_ps) >= 2:
                    check_same_sku(_ps[:6], _client, settings.reports_dir, limit=2)
        except Exception as _exc2:  # noqa: BLE001
            print("[regen] 同款比对跳过:", str(_exc2)[:120])
    except Exception as _exc:  # noqa: BLE001
        print("[regen] 图内中文检测跳过:", str(_exc)[:120])

    # 登记批次档案（群 ↔ 供应商缩写 ↔ 批次编号）：只要群里声明过批次就记，
    # 不依赖有没有资料缺口。这样新群被拉进来、@01 发「供应商：X 批次编号：Y」后，
    # 批次下拉和工作流里立刻能看到这个批次（2026-11-11 用户要求自动更新）。
    try:
        from .sop_extract import extract_batch_declarations
        from .team_messages import recent_messages

        recent = recent_messages(settings.db_path, limit=3000)
        added = store.upsert_batch_registry(extract_batch_declarations(recent))
        if added:
            print("[regen] 新增批次档案", added, "个")
    except Exception as exc:  # noqa: BLE001
        print("[regen] 批次档案登记失败:", str(exc)[:200])

    # 生成金山六表的待写入行（结构化），供前端「一键复制一行」用。
    # 注意：这里只存字段名→值的映射，粘贴时的列顺序由前端按目标子表决定。
    # 改为放在 build_items 之后、只处理真正进待办的批次（见下方）。
    try:
        send_result = auto_send_questions(settings, run, store)
    except Exception as exc:  # noqa: BLE001
        send_result = {"error": str(exc)[:200]}

    # 自动发送失败的批次：把「发送」类待办降级为人工发送（草稿全文在 detail 里可复制）
    keep_send: set[str] = set()
    if isinstance(send_result, dict):
        for err in send_result.get("errors") or []:
            code = str(err).split(":")[0].strip()
            if code:
                keep_send.add(code)
        if send_result.get("manual_all"):
            # 整批转人工：所有「发送」类 gate 的批次都放行，让草稿进待办
            for gate in run.get("gates") or []:
                if "发送" in str(gate.get("title") or ""):
                    bid = str(gate.get("batch_id") or "")
                    if bid:
                        keep_send.add(bid)
    items = build_items(run, keep_send_batches=keep_send)
    count = store.replace_todos(items)

    # 真实进待办的批次集合：kdocs 待写入行、验收项都只跟它对齐，
    # 不再读 run["batches"]（那是中间产物，混着没生成待办的内部群历史批次）。
    real_batches: set[str] = {str(it.get("batch_id") or "") for it in items if it.get("batch_id")}

    # 生成金山六表待写入行：只处理真正进待办的批次。
    try:
        from .kdocs_writer import COMMON_WRITABLE, build_category_row

        _today = time.strftime("%Y/%m/%d")
        meta = {str(b.get("batch_id") or ""): b for b in (run.get("batches") or [])}
        for bid in real_batches:
            batch = meta.get(bid) or {}
            skus = batch.get("skus") or []
            rows: list[dict[str, Any]] = []
            for rec in skus:
                if not isinstance(rec, dict):
                    continue
                rec = dict(rec)
                rec.setdefault("category", batch.get("category"))
                rec.setdefault("distribution", batch.get("distribution"))
                rec.setdefault("supplier_code", batch.get("supplier_code"))
                rec.setdefault("supplier_name", batch.get("supplier_name"))
                row, _warn = build_category_row(rec, COMMON_WRITABLE, today=_today)
                if row:
                    rows.append({"sku": str(rec.get("sku") or ""), "fields": row})
            if rows:
                store.replace_kdocs_rows(bid, rows)
        # 清掉不在待办里的旧 kdocs 行（历史内部群批次遗留）
        removed = store.prune_kdocs_rows(real_batches)
        if removed:
            print(f"[kdocs_rows] 清理脏数据 {removed} 行", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[kdocs_rows] 生成失败: {type(exc).__name__}: {exc}", flush=True)

    # 验收工作台的数据源：从最终落入待办的批次反推，而不是读 run["batches"]。
    # run["batches"] 是中间产物，里面还混着没生成任何待办的批次（内部群历史批次、
    # 没 SKU 的声明等），直接读会把验收台刷成几十条脏数据。
    try:
        seen_batches: dict[str, list[dict[str, Any]]] = {}
        for it in items:
            bid = str(it.get("batch_id") or "")
            if bid:
                seen_batches.setdefault(bid, []).append(it)
        # 批次级信息（类目、供应商）从 run["batches"] 里补，只在批次确实进待办时用
        meta = {str(b.get("batch_id") or ""): b for b in (run.get("batches") or [])}
        for bid, its in seen_batches.items():
            b = meta.get(bid) or {}
            rows = store.kdocs_rows(bid)
            filled = total = 0
            for r in rows:
                for v in (r.get("fields") or {}).values():
                    total += 1
                    if str(v).strip():
                        filled += 1
            rate = int(filled * 100 / total) if total else 0
            summary = "%s %s整理产出：待办 %d 条、待写入 %d 行、字段完整度 %d%%" % (
                bid, str(b.get("category") or ""), len(its), len(rows), rate)
            detail = {
                "batch_id": bid,
                "supplier_code": b.get("supplier_code") or "",
                "category": b.get("category") or "",
                "todo_count": len(its),
                "row_count": len(rows),
                "field_rate": rate,
            }
            store.upsert_acceptance("batch_finish", bid, summary,
                                    json.dumps(detail, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        print(f"[acceptance] 生成失败: {type(exc).__name__}: {exc}", flush=True)

    result = {
        "ok": True,
        "batches": len(run.get("batches") or []),
        "gates": len(run.get("gates") or []),
        "imported": count,
        "seconds": round(time.time() - started, 1),
        "with_note": sum(1 for i in items if i.get("detail")),
        "auto_send": send_result,
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    # 留一份快照，方便排查「这批待办是怎么来的」
    try:
        out = settings.reports_dir / "regen_last.json"
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    # 记录已处理到的消息水位，下次没有再新消息就直接跳过
    if cur_seq:
        try:
            marker.write_text(watermark, encoding="utf-8")
        except OSError:
            pass
    return result
