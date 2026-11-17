"""资料整理群预审（2026-11-16 用户要求）。

开发/数据人员在资料整理群发的资料，**不等批次被 @ 声明就先审好**，
等数据人员拉 01 进群并 @ 之后，批次一建立就能直接展示「AI 已审核资料」，省时间。

- 独立模块：regen 的「消息没变就跳过」早退分支也要能调用它
- 限流 60 个新文件/轮，避免一次审几千张把机器打满
- 增量：文件 mtime+size 未变 → 跳过（见 intake_audit 表）
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

def preaudit_intake(settings: Any) -> None:
    import json as _json
    import sqlite3 as _sq2
    import time

    from .file_audit import audit_one, audit_archive, _kind_of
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
    # 全库声明时间线（用于「文件属于时间最近的声明」归属，与 _intake_files_for_batch 同规则）
    import bisect as _bs
    import re as _re

    _decls: list[tuple[int, str]] = []
    try:
        _cd = _sq2.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=10)
        for _row in _cd.execute(
            "SELECT msgtime, raw_json FROM messages WHERE raw_json LIKE '%编号：%'"
            " OR raw_json LIKE '%编号:%' ORDER BY msgtime"
        ):
            _mt = int(_row[0] or 0)
            _mm = _re.search(r"编号[:：]\s*([A-Za-z0-9\-]+)", str(_row[1] or ""))
            if _mt and _mm:
                _decls.append((_mt, _mm.group(1).upper()))
        _cd.close()
    except Exception:
        _decls = []
    _decl_times = [d[0] for d in _decls]

    def _batch_of(mt: int) -> str:
        """文件属于时间上最近的声明批次（同 _intake_files_for_batch 的规则）。"""
        if not _decl_times or not mt:
            return ""
        i = _bs.bisect(_decl_times, mt)
        cands = []
        if i > 0:
            cands.append((mt - _decl_times[i - 1], _decls[i - 1][1]))
        if i < len(_decl_times):
            cands.append((_decl_times[i] - mt, _decls[i][1]))
        if not cands:
            return ""
        _delta, _bid = min(cands, key=lambda x: x[0])
        return _bid

    _done = 0
    for _r in _cands:
        if _done >= 30:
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
                "SELECT mtime, size, batch_id FROM intake_audit WHERE file_path = ?", (_p,)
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
                "  ai_final, ai_status, batch_id, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (_p, _nm, str(_res.get("kind") or _kind), str(_res.get("status") or ""),
                 _json.dumps(_res.get("issues") or [], ensure_ascii=False),
                 _json.dumps(_res.get("actions") or [], ensure_ascii=False),
                 int(_res.get("width") or 0), int(_res.get("height") or 0),
                 _sig[0], _sig[1], _final, _ast,
                 _batch_of(int(_r["msgtime"] or 0)),
                 time.strftime("%Y-%m-%d %H:%M:%S")),
            )
            _tc2.commit()
            _tc2.close()
            _done += 1
        except Exception:
            pass
    if _done:
        print(f"[regen] 预审资料整理群 {_done} 个新文件")

