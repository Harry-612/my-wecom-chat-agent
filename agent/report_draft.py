"""「整理完成汇报」：按内部群里的真实写法实时生成，所有批次一视同仁。

2026-11-09 用户要求：「整理完成汇报模版一定要根据资料整理群历史聊天记录模版
实时生成，所有批次都是这样」。所以这里没有任何写死的成品文案，分三步：

1) **学格式**：每次生成都重新读「资料整理群 / 运营部-后端」最近的真实完成汇报，
   学出分隔符、编号前缀、SKU 大小写、备注前缀、备注编号符、路径前缀、网盘根路径、
   以及备注条目的常见话题顺序。开发者改写法，系统下一次生成就跟着变。
   注意：群里 mixed 消息的 text 片段正文是 ``{"content": "..."}`` 的 JSON 包裹，
   必须先拆包，否则会把「一部分销 供应商：XXX 编号：XXX」这种**指派消息**
   错当成汇报样本（旧版本的 bug）。
2) **取本批次事实**：分销类型 / 供应商 / 类目 来自本批次指派消息和奥塔表行；
   同供应商的历史汇报可补类目；SKU 数来自奥塔表行。
3) **抽本批次备注**：包装、认证、产品链接、自提/一件代发、库存补货、说明书…
   从本批次供应商群、私聊、内部群的相关消息里抽陈述句，供应商的「是的 / 支持的」
   这类短答复会和前面的提问配对成一条；奥塔表里的中文键（库存数等）做兜底。
   按学到的条目顺序排好，绝不凭空编造「无认证 / 英文包装」之类结论。
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path
from typing import Any

NETDISK_ROOT = r"\\192.0.2.42\示例企业\供应商图片"

# 发完成汇报的两个内部群（roomid → 说明）
REPORT_ROOMS = (
    "wrsample7db9a5aab8",  # 资料整理群
    "wrsample994fb45fd4",  # 运营部-后端
)

DIST_CN = {
    "一部": "一部分销", "二部": "二部分销", "*部": "",
    "一部二部": "一部二部分销",
}

# 默认格式（一条样本都学不到时兜底）
DEFAULT_FORMAT: dict[str, Any] = {
    "sep": "，",               # 开头行分隔符
    "batch_word": "批次编号",  # 批次编号 / 编号
    "sku_case": "SKU",         # SKU / sku
    "note_prefix": "",         # 备注： / ""
    "note_number": "、",       # 1、 / 1.
    "path_prefix": "",         # 路径： / ""
    "path_root": NETDISK_ROOT,
    "country_roots": {},       # 国家 → 带（国家）的网盘根路径
    "topic_order": [],         # 历史汇报里备注话题的常见顺序
    "samples": 0,
    "latest_head": "",
}

# 备注话题：顺序即「同一句话命中多个话题时的优先级」
TOPIC_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("package", ("包装", "中文", "英文")),
    ("cert", ("认证", "证书")),
    ("link", ("产品链接", "商品链接", "链接")),
    ("shipping", ("自提", "一件代发", "代发", "物流", "快递", "面单",
                  "运费", "DDP", "FedEx", "UPS", "DHL", "发货", "承运", "仓库")),
    ("stock", ("库存", "补货", "在途", "到货", "到港", "备货")),
    ("manual", ("说明书", "尺寸图", "场景图", "白底图", "图片", "视频", "组装")),
    ("price", ("价格", "结算", "美金", "账期", "收款", "操作费", "供货价")),
)

# 中文键名兜底：奥塔表里的字段 → 备注里怎么念
FIELD_NOTES: tuple[tuple[str, str], ...] = (
    ("包装语言", "包装：%s"),
    ("认证", "认证：%s"),
    ("产品链接", "产品链接：%s"),
    ("发货方式", "发货：%s"),
    ("说明书", "说明书：%s"),
    ("补货计划", "补货：%s"),
)

UNC_RE = re.compile(r"\\\\192\.168\.0\.119\\")
REPORT_RE = re.compile(r"新增\s*\d+\s*款\s*sku", re.I)
NUMBER_RE = re.compile(r"^\s*\d{1,2}\s*[、.．](?!\d)\s*")
# @ 群成员要去掉，但邮箱 user@example.invalid 里的 @ 不能动
MENTION_RE = re.compile(r"(?<![A-Za-z0-9])@[\w\u4e00-\u9fa5（）()·\-]+")
BRACKET_RE = re.compile(r"\[[^\]]{1,12}\]")
QUESTION_RE = re.compile(r"请问|麻烦|辛苦|吗[？?]|呢[？?]|[？?]|是否|能否|可否|有没有")
SKIP_RE = re.compile(
    r"^【示例企业档案系统】|测试消息|^批次号\d|^好的[，,。.!！]?$|^收到|^谢谢|^OK$|^ok$"
    r"|^(产品|包装)?(尺寸|重量|净重)[：:]|^(产品|包装)(尺寸|重量|净重)"
    r"|^路径\s*[:：]|^\s*\\\\192\.168\.0\.119"
)
BATCH_TOKEN_RE = re.compile(r"[A-Z]{2,8}\d{6,}")
# 库存更新群/运营通知群的广播，不是完成汇报里的备注条目
NOTICE_RE = re.compile(r"请注意|退运进度|已上架|已上传至[^，,]*网盘|更新SKU为")

OUR_USERS = {"Memberdcc74", "示例成员e13c"}
NONE = "__none__"  # 「这一项没有」也要算一票，不能被当成空票丢掉
PURE_ANSWER_RE = re.compile(
    r"^(是的|是|对|对的|嗯|可以|可以的|支持|支持的|通用|好|好的|有|有的|OK|ok|"
    r"没问题|没有|无|不|不行|不支持|不能|不可以)[。.!！，,\s]*$")
CASUAL_RE = re.compile(
    r"^(是的|对|好的|收到|谢谢|不客气|可以的|美金哈|嗯|OK|ok)[，,、\s：:]")
STRONG_TOPIC_RE = re.compile(
    r"自提|一件代发|认证|证书|说明书|补货|库存|包装|产品链接|商品链接|场景图|尺寸图|白底图")


# --------------------------------------------------------------------------
# 消息文本：拆包 / 清洗
# --------------------------------------------------------------------------

def _clean(value: Any) -> str:
    return str(value or "").strip()


def _unwrap(value: Any) -> str:
    """拆掉 mixed 消息里 ``{"content": "..."}`` 这一层 JSON 包裹（可能嵌套）。"""
    s = str(value or "")
    for _ in range(3):
        t = s.strip()
        if not (t.startswith("{") and '"content"' in t[:40]):
            break
        try:
            j = json.loads(t)
        except (ValueError, TypeError):
            break
        if not isinstance(j, dict) or "content" not in j:
            break
        s = str(j.get("content") or "")
    return s.replace("\xa0", " ").strip()


def _text_of(raw: str) -> str:
    """从一条会话存档消息里取纯文本（text / mixed 两种形态都支持）。"""
    try:
        j = json.loads(raw)
    except (ValueError, TypeError):
        return ""
    parts: list[str] = []
    if isinstance(j.get("text"), dict):
        parts.append(_unwrap(j["text"].get("content")))
    if isinstance(j.get("mixed"), dict):
        for it in j["mixed"].get("item") or []:
            if it.get("type") == "text":
                parts.append(_unwrap(it.get("content")))
    if isinstance(j.get("markdown"), dict):
        parts.append(_unwrap(j["markdown"].get("content")))
    return "\n".join(p for p in parts if p)


def _strip_quote(text: str) -> str:
    """引用/回复消息只保留本轮真正说的话，别把被引用的旧消息当成本批次事实。"""
    t = str(text or "")
    for sep in ("------", "- - - - - - - - - - - - - - -", "—— 以上"):
        if sep in t:
            t = t.split(sep, 1)[1]
            break
    return t


def _clean_line(line: str) -> str:
    s = str(line or "").replace("\xa0", " ").strip()
    s = NUMBER_RE.sub("", s)
    s = MENTION_RE.sub("", s)
    s = BRACKET_RE.sub("", s)
    s = re.sub(r"^[\"“”「」\s]+", "", s)
    s = re.sub(r"^(你好|您好|Hi|hi|哈喽)[，,、\s：:]+", "", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" 　,，;；:：。.、")
    return s


def _is_question(s: str) -> bool:
    return bool(QUESTION_RE.search(s))


def _topic(s: str) -> str:
    for key, words in TOPIC_RULES:
        if any(w.lower() in s.lower() for w in words):
            return key
    return "other"


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[tuple]:
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []


def _connect(path: str | Path) -> sqlite3.Connection | None:
    p = Path(path)
    if not p.exists():
        return None
    try:
        return sqlite3.connect(str(p))
    except sqlite3.Error:
        return None


# --------------------------------------------------------------------------
# 一、实时学格式
# --------------------------------------------------------------------------

def _is_report(text: str) -> bool:
    """只认真正的「完成汇报」：新增N款SKU + 编号。指派消息不含「新增N款SKU」。"""
    if not REPORT_RE.search(text):
        return False
    return bool(re.search(r"(?:批次)?编号", text))


def _vote(samples: list[str], detect, default: Any) -> Any:
    """新鲜度加权投票：最新一条权重最高，开发者一改写法下一次生成立刻跟上。

    ``NONE`` 是一个真实取值（例如「这条汇报没有备注前缀」），必须计票，
    最后再还原成空字符串。
    """
    votes: Counter = Counter()
    for i, t in enumerate(samples):
        v = detect(t)
        if v in (None, ""):
            continue
        weight = 20 if i == 0 else (5 if i < 3 else (2 if i < 6 else 1))
        votes[v] += weight
    if not votes:
        return default
    top = votes.most_common()
    winner = detect(samples[0]) if (len(top) > 1 and top[0][1] == top[1][1]) else top[0][0]
    if winner in (None, ""):
        return default
    return "" if winner == NONE else winner


def _path_root_of(text: str) -> str:
    m = re.search(
        r"\\\\192\.168\.0\.119\\[^\r\n]*?供应商图片(?:（[^）]+）)?", text)
    return m.group(0) if m else ""


def learn_report_format(db_path: str | Path, sample_limit: int = 12) -> dict[str, Any]:
    """从内部群最近的真实完成汇报里学当前写法。学不到就返回默认格式。"""
    fmt = dict(DEFAULT_FORMAT)
    fmt["country_roots"] = {}
    fmt["topic_order"] = []
    conn = _connect(db_path)
    if conn is None:
        return fmt

    marks = ",".join("?" * len(REPORT_ROOMS))
    rows = _rows(
        conn,
        f"SELECT seq, raw_json FROM messages WHERE roomid IN ({marks}) "
        "ORDER BY seq DESC LIMIT 800",
        REPORT_ROOMS,
    )
    conn.close()

    # 两个群经常转发同一份汇报，按正文去重，只留最新的一份
    samples: list[str] = []
    seen: set[str] = set()
    for _seq, raw in rows:
        t = _text_of(raw)
        if not _is_report(t):
            continue
        sig = re.sub(r"\s+", "", t)[:220]
        if sig in seen:
            continue
        seen.add(sig)
        samples.append(t)
        if len(samples) >= sample_limit:
            break
    if not samples:
        return fmt
    fmt["samples"] = len(samples)
    fmt["latest_head"] = next(
        (ln.strip() for ln in samples[0].splitlines() if ln.strip()), "")

    def sep_of(t: str) -> str:
        line = next((ln for ln in t.splitlines() if "分销" in ln), "")
        m = re.search(r"部分销\s*([，,、])", line)
        return "、" if (m and m.group(1) == "、") else ("，" if m else "")

    def batch_word_of(t: str) -> str:
        if "批次编号" in t:
            return "批次编号"
        return "编号" if "编号" in t else ""

    def sku_case_of(t: str) -> str:
        m = re.search(r"新增\s*\d+\s*款\s*(SKU|sku|SkU)", t)
        return m.group(1) if m else ""

    def note_prefix_of(t: str) -> str:
        return "备注：" if re.search(r"(?m)^\s*备注\s*[:：]\s*$", t) else NONE

    def note_number_of(t: str) -> str:
        m = re.search(r"(?m)^\s*1\s*([、.．])(?!\d)\s*", t)
        if not m:
            return ""
        return "." if m.group(1) in ".．" else "、"

    def path_prefix_of(t: str) -> str:
        return "路径：" if re.search(r"路径\s*[:：]", t) else NONE

    fmt["sep"] = _vote(samples, sep_of, fmt["sep"])
    fmt["batch_word"] = _vote(samples, batch_word_of, fmt["batch_word"])
    fmt["sku_case"] = _vote(samples, sku_case_of, fmt["sku_case"])
    fmt["note_prefix"] = _vote(samples, note_prefix_of, fmt["note_prefix"])
    fmt["note_number"] = _vote(samples, note_number_of, fmt["note_number"])
    fmt["path_prefix"] = _vote(samples, path_prefix_of, fmt["path_prefix"])

    # 网盘根路径：多数票；顺带记下带（国家）的变体，供欧洲批次使用
    roots = [_path_root_of(t) for t in samples]
    usable = [r for r in roots if r]
    if usable:
        fmt["path_root"] = Counter(usable).most_common(1)[0][0] or NETDISK_ROOT
    country_roots: dict[str, str] = {}
    for r in usable:
        m = re.search(r"（([^）]+)）", r)
        if m:
            country_roots[m.group(1)] = r
    fmt["country_roots"] = country_roots

    # 备注话题顺序：按最近几条汇报里编号行的出现顺序累积
    order: list[str] = []
    for t in samples[:8]:
        for line in t.splitlines():
            if not NUMBER_RE.match(line):
                continue
            k = _topic(_clean_line(line))
            if k != "other" and k not in order:
                order.append(k)
    fmt["topic_order"] = order
    return fmt


# --------------------------------------------------------------------------
# 二、本批次的头部字段
# --------------------------------------------------------------------------

def _batch_code(batch_id: str) -> str:
    m = re.match(r"([A-Za-z]{2,8})\d{6,}", str(batch_id or "").strip())
    if not m:
        return ""
    code = m.group(1).upper()
    return "" if code.startswith("UNASSIGN") else code


def find_batch_meta(db_path: str | Path, batch_id: str,
                    supplier_code: str) -> dict[str, str]:
    """从指派消息 / 历史汇报里补出分销类型、供应商中文名、类目。"""
    out: dict[str, str] = {"distribution": "", "supplier_name": "",
                           "category_cn": "", "source": ""}
    conn = _connect(db_path)
    if conn is None:
        return out
    rows = _rows(conn, "SELECT seq, raw_json FROM messages ORDER BY seq DESC LIMIT 2500")
    conn.close()

    bid = str(batch_id or "").strip()
    for seq, raw in rows:
        t = _text_of(raw)
        if bid and bid in t and not out["distribution"]:
            m = re.search(r"(一部二部|一部|二部|\*)部分销", t)
            if m:
                out["distribution"] = DIST_CN.get(m.group(1), "")
            sm = re.search(r"供应商\s*[:：;]\s*([^\s，,；;：:]+)", t)
            if sm and not out["supplier_name"]:
                out["supplier_name"] = sm.group(1).strip("（）()")
            cm = re.search(r"([\u4e00-\u9fa5与]{2,10})\s*新增\s*\d+\s*款", t)
            if cm and not out["category_cn"]:
                out["category_cn"] = cm.group(1)
            if out["distribution"] or out["supplier_name"]:
                out["source"] = "指派消息 seq=%s" % seq
        # 同供应商的历史汇报可补类目（本批次没有指派消息时很有用）
        if (supplier_code and not out["category_cn"] and _is_report(t)
                and supplier_code.upper() in t.upper()):
            cm = re.search(r"[,，]\s*([\u4e00-\u9fa5与]{2,10})\s*新增\s*\d+\s*款", t)
            if cm:
                out["category_cn"] = cm.group(1)
                out["source"] = "历史汇报 seq=%s" % seq
    return out


# --------------------------------------------------------------------------
# 三、本批次的备注
# --------------------------------------------------------------------------

# 内部工作群的群名特征：这些群里的对话是同事讨论，不是供应商答复
INTERNAL_ROOM_KEYS = ("测试", "运营部", "资料整理", "产品信息", "内部")


def _internal_rooms(team_db: Path) -> set[str]:
    """按群名识别内部工作群（含 AI测试群/资料整理群/运营部-后端/产品信息通知群）。"""
    conn = _connect(team_db)
    if conn is None:
        return set(REPORT_ROOMS)
    rows = _rows(conn, "SELECT roomid, group_name FROM supplier_groups")
    conn.close()
    out = set(REPORT_ROOMS)
    for rid, name in rows:
        if rid and any(k in str(name or "") for k in INTERNAL_ROOM_KEYS):
            out.add(str(rid))
    return out


def _supplier_rooms(team_db: Path, supplier_code: str) -> set[str]:
    """找该供应商的群：先按缩写精确匹配，再按缩写表里的中文名模糊匹配群名。

    为什么要有第二层：很多群名只有中文（「深圳示例企业&万和电气」），库里 supplier_code
    是空的，只按缩写匹配会一个群都找不到 → 取不到聊天记录 → 完成汇报备注全空。
    """
    code = _clean(supplier_code)
    if not code:
        return set()
    conn = _connect(team_db)
    if conn is None:
        return set()
    rows = _rows(conn, "SELECT roomid FROM supplier_groups WHERE supplier_code = ?",
                 (code,))
    rooms = {str(r[0]) for r in rows if r[0] and r[0] not in REPORT_ROOMS}
    if rooms:
        conn.close()
        return rooms

    # 第二层：缩写 → 中文名（缩写表）→ 群名包含该中文名的群
    names: list[str] = []
    try:
        for r in _rows(conn, "SELECT supplier_name FROM supplier_aliases WHERE supplier_code = ?", (code,)):
            if r[0]:
                names.append(_clean(str(r[0])))
    except Exception:
        pass
    if not names:
        # 缩写表没有就退一步：群名里直接包含缩写也算
        for r in _rows(conn, "SELECT roomid FROM supplier_groups WHERE group_name LIKE ?", (f"%{code}%",)):
            if r[0] and r[0] not in REPORT_ROOMS:
                rooms.add(str(r[0]))
    else:
        for name in names:
            if len(name) < 2:
                continue
            for r in _rows(conn, "SELECT roomid FROM supplier_groups WHERE group_name LIKE ?", (f"%{name}%",)):
                if r[0] and r[0] not in REPORT_ROOMS:
                    rooms.add(str(r[0]))
    conn.close()
    return rooms


def _batch_messages(db_path: str | Path, batch_id: str, supplier_code: str,
                    skus: list[str]) -> list[dict[str, Any]]:
    """取本批次相关的消息：供应商群全量 + 任何提到批次号/SKU 的消息（含私聊）。"""
    conn = _connect(db_path)
    if conn is None:
        return []
    team_db = Path(db_path).parent / "team.db"
    rooms = _supplier_rooms(team_db, supplier_code)
    rows = _rows(conn, "SELECT msgid, seq, roomid, from_user, raw_json "
                       "FROM messages ORDER BY seq")
    conn.close()

    bid = str(batch_id or "").upper()
    sku_set = {str(s).upper() for s in (skus or []) if s}
    decoded = [(str(msgid), int(seq or 0), str(roomid or ""),
                str(from_user or ""), _text_of(raw)) for msgid, seq, roomid, from_user, raw in rows]
    room_counts = Counter(d[2] for d in decoded)

    # 批次号第一次出现在哪个群，就把那个群里此后的对话也算作本批次上下文。
    # 只认「供应商群 / 小群」：几百条消息的通知群（库存更新通知群）是广播，
    # 不属于某个批次，放进来会把别的批次的事实串进汇报。
    internal_rooms = _internal_rooms(team_db)
    anchor: dict[str, int] = {}
    for _msgid, seq, rid, _from, text in decoded:
        if (bid and bid in text.upper() and rid not in internal_rooms
                and rid not in anchor and room_counts[rid] <= 200):
            anchor[rid] = seq
    window_rooms = set(anchor)

    picked: dict[str, dict[str, Any]] = {}
    for msgid, seq, rid, from_user, text in decoded:
        upper = text.upper()
        # 整条消息就是别人的完成汇报 / 指派 / 别的批次，直接丢掉，
        # 否则汇报里的编号备注行会被当成当前批次的事实。
        if _is_noise(text) or _foreign_batch(text, bid):
            continue
        by_bid = bool(bid and bid in upper)
        by_code = bool(supplier_code and supplier_code.upper() in upper)
        by_room = rid in rooms
        by_window = rid in window_rooms and seq >= anchor[rid] - 3
        # 只按 SKU 命中的消息风险极高：演示/历史数据里不同批次复用同一个 SKU，
        # 会把别的供应商的包装、认证、运价串进本批次。所以 SKU 命中必须同时
        # 带上批次号或供应商缩写，否则宁可不写备注（缺数据不凭空补）。
        by_sku = (any(s in upper for s in sku_set) and (by_bid or by_code))
        if not (by_bid or by_sku or by_room or by_window):
            continue
        # 内部工作群（AI测试群/资料整理群/运营部-后端/产品信息通知群）里的对话是同事讨论，
        # 不是供应商答复。按铁律：备注只从本批次供应商群/私聊抽，内部群一律不进。
        if rid in internal_rooms:
            continue
        picked[msgid] = {"seq": seq, "roomid": rid, "from": from_user,
                         "text": text, "primary": by_room or by_window or by_bid}
    return sorted(picked.values(), key=lambda m: m["seq"])


def _is_assignment(text: str) -> bool:
    return bool(re.search(r"部分销", text) and re.search(r"供应商\s*[:：;]", text)
                and not REPORT_RE.search(text))


def _foreign_batch(text: str, batch_id: str) -> bool:
    """消息里出现了别的批次编号 → 不属于当前批次，别把它的备注串过来。"""
    tokens = set(BATCH_TOKEN_RE.findall(str(text or "").upper()))
    if not tokens:
        return False
    return str(batch_id or "").upper() not in tokens


def _is_noise(text: str) -> bool:
    if SKIP_RE.search(text) or NOTICE_RE.search(text):
        return True
    if _is_report(text) or _is_assignment(text):
        return True
    # 一条消息里塞了多个批次编号：批量指派，不属于某一个批次
    if len(set(BATCH_TOKEN_RE.findall(text.upper()))) >= 2:
        return True
    return False


def _qa_note(question: str, answer: str) -> str:
    """把「认证也是通用的吗？」「是的」这种短问答合成一条可写进汇报的事实。"""
    raw = str(answer or "").strip()
    a = re.sub(r"[\s。.!！~，,）)]", "", raw)
    # 「是的，自提你们安排快递，仓库有人打单子安排发货」这类带实质信息的答复，
    # 直接把后半句作为备注，比硬套「支持/通用」更贴近群里原话。
    compound = re.match(
        r"^(是的|是|对|对的|支持|支持的|可以|可以的|好的|嗯)[，,、：:\s]*(.+)$", raw)
    if (compound and len(compound.group(2)) >= 8
            and STRONG_TOPIC_RE.search(compound.group(2))):
        return compound.group(2).strip(" ，,。.!！")
    yes_words = {"是的", "是", "对", "对的", "嗯", "可以", "可以的", "支持",
                 "支持的", "通用", "好", "好的", "有", "有的", "没问题", "OK", "ok",
                 "后续会补的", "会补的"}
    no_words = {"没有", "无", "不", "不行", "不支持", "不能", "不可以",
                "暂不支持", "暂无", "不会"}
    if a in yes_words:
        yes = True
    elif a in no_words:
        yes = False
    else:
        return ""
    q = str(question or "")
    kw = ""
    for k in ("说明书", "认证", "证书", "产品链接", "商品链接", "自提",
              "一件代发", "补货", "库存", "场景图", "尺寸图", "白底图", "包装"):
        if k in q:
            kw = k
            break
    if not kw:
        return ""
    if "通用" in q:
        return kw + ("通用" if yes else "不通用")
    if "支持" in q or "是否" in q or "能否" in q or "可否" in q:
        return kw + ("支持" if yes else "不支持")
    if "补货" in q:
        return "后续会补货" if yes else "暂无补货计划"
    if "有无" in q or "有没有" in q:
        return ("有" + kw) if yes else ("无" + kw)
    return ""


def collect_batch_notes(db_path: str | Path, batch_id: str, supplier_code: str,
                        skus: list[str], fields: dict[str, Any] | None = None,
                        fmt: dict[str, Any] | None = None,
                        limit: int = 8) -> list[str]:
    """从本批次的聊天记录里抽备注，按历史汇报的话题顺序排好。"""
    fmt = fmt or dict(DEFAULT_FORMAT)
    fields = fields or {}
    msgs = _batch_messages(db_path, batch_id, supplier_code, skus)
    candidates: list[tuple[int, str, str, bool]] = []  # (seq, 文本, 话题, 是否本群一手)

    for idx, m in enumerate(msgs):
        text = _strip_quote(m["text"])
        if not text.strip():
            continue

        # 1) 供应商的短答复，跟前一条我方提问配对
        if m["from"] not in OUR_USERS and len(text) <= 40 and not _is_noise(text):
            for prev in reversed(msgs[max(0, idx - 4):idx]):
                pt = _strip_quote(prev["text"])
                if not pt or not _is_question(pt):
                    continue
                note = _qa_note(pt, text)
                if note:
                    candidates.append((m["seq"], note, _topic(note), True))
                break

        # 2) 陈述句本身（去掉提问、路径、汇报头、系统消息）。
        #    供应商常把一句话拆成几行发（「你好，最新库存」/「72台黑色」…），
        #    短消息合并成一条，否则只剩半句没有信息量。
        lines = [_clean_line(ln) for ln in text.splitlines()]
        lines = [ln for ln in lines if ln]
        if 1 < len(lines) <= 5 and sum(len(ln) for ln in lines) <= 100:
            units = ["，".join(lines)]
        else:
            units = lines
        for s in units:
            if len(s) < 4 or len(s) > 180:
                continue
            if _is_noise(s) or _is_question(s):
                continue
            k = _topic(s)
            if k == "other":
                continue
            # 寒暄、纯答复由问答配对表达，不单列成备注
            if PURE_ANSWER_RE.match(s) or CASUAL_RE.match(s):
                continue
            candidates.append((m["seq"], s, k, bool(m.get("primary"))))

    # 3) 奥塔表中文键兜底：库存数等
    stock = fields.get("库存数")
    if stock not in (None, ""):
        candidates.append((10**9, "库存为%s" % _clean(stock), "stock", True))
    for key, tpl in FIELD_NOTES:
        v = _clean(fields.get(key))
        if v and not any(v in c[1] for c in candidates):
            candidates.append((10**9, tpl % v, _topic(v + key), True))

    # 去重 + 每个话题最多 2 条 + 总数上限
    order = {k: i for i, k in enumerate(fmt.get("topic_order") or [])}
    notes: list[str] = []
    seen: set[str] = set()
    per_topic: Counter = Counter()
    filtered = [c for c in candidates if not _is_noise(c[1])]
    filtered.sort(key=lambda c: (order.get(c[2], 99), 0 if c[3] else 1, c[0]))
    for _seq, text, topic, _primary in filtered:
        sig = re.sub(r"[\s，,。.、：:]", "", text)
        if not sig or sig in seen:
            continue
        if per_topic[topic] >= 2:
            continue
        seen.add(sig)
        per_topic[topic] += 1
        notes.append(text)
        if len(notes) >= limit:
            break
    return notes


# --------------------------------------------------------------------------
# 四、组装
# --------------------------------------------------------------------------

# 完成汇报「备注」的 13 条检查规则（2026-11-12 用户逐条给定，规则本身写死不可改）。
# 输出时只列**有问题的条目**（没问题 / 没特殊情况 / 没限制的不写），编号沿用规则号，
# 让人一眼看出这条对应哪一类。备注内容按实际填，不套话。
NOTE_RULES: tuple[tuple[int, str, tuple[str, ...]], ...] = (
    (1, "产品包装是否为英文", ("包装", "英文", "中文包装")),
    (2, "无法提供/暂时无法提供的产品信息、资料", ("说明书", "链接", "白底图", "无法提供", "缺资料", "没有链接", "缺说明书", "缺认证")),
    (3, "无法满足的要求", ("物流有限制", "价格不固定", "做不了", "无法满足", "无法做到")),
    (4, "不固定的费用（打包费/装箱单等未计入 DDP/一件代发）", ("打包费", "装箱单", "贴标费", "不固定费用")),
    (5, "供应商需要我方注意的事项", ("注意", "提醒", "备注一下", "需要说明")),
    (6, "使用限制（平台/亚马逊图片等）", ("平台", "亚马逊", "不能上架", "不能用", "限制")),
    (7, "只能提供实拍图/需要自行作图", ("实拍", "作图", "自行作", "需要自己修", "没有白底")),
    (8, "不支持自提 / 一件代发", ("不支持自提", "不支持一件代发", "一件代发不符合", "只能自提", "只能代发", "不能自提", "不能一件代发", "不支持代发")),
    (9, "欧洲发货地与物流", ("欧洲", "德国发货", "发货地", "发货物流", "海外仓")),
    (10, "提供了数据但有误、无法给出准确值", ("有误", "不准确", "不确定准确", "数据不对")),
    (11, "活动价", ("活动价", "促销价", "特价")),
    (12, "补货计划", ("补货", "到货", "备货")),
    (13, "价格（DDP/一件代发/运费）不固定", ("价格不固定", "ddp不固定", "运费不固定", "价格会变")),
)


def normalize_note_style(text: str) -> str:
    """把聊天里抽出的备注改成数据人员汇报的陈述式短句。

    资料整理群里的写法是「缺说明书，请补充--英文版本说明书」这种一句话事实，
    不带「可以要，最好英文的」「也行」这类对话补充。这里做三件事：
    只取第一个分句、去掉口语尾巴、限长。
    """
    s = str(text or "").strip()
    if not s:
        return ""
    # ---------- 像不像「数据人员的汇报备注」，按真实汇报的特征筛 ----------
    # 真实汇报的样子（资料整理群里）：
    #   1.包装为英文
    #   2.FY76946无尺寸图
    #   6.从波兰仓发货，DDP为发往西班牙的一件代发价格，供应商按美金结算
    # 特征：短句、陈述、无对话人称、有判定词、带 SKU。
    # 反例（现在会漏出去的）：
    #   「内部示例内容。这里可能有误」「有，具体数据你」
    #   「这个标签我不确定，因为当时有对过这个仓库，有可能了标签，但」

    # 1) 对话人称：汇报里不会出现「你/我/我们/咱」
    if re.search(r"(你|您|咱)", s):
        return ""
    if re.search(r"(?<![供需客用])我(?!们公司)(?![司方])", s) and "我们公司" not in s:
        # 允许「我们公司」，其余第一人称一律不要
        if re.search(r"[我们]的|我们发|我们这边|我确认|我看了", s):
            return ""
    # 2) 猜测/推脱语气 + 追问话术（「请补充」「谢谢」「麻烦」是发给供应商的，不是汇报）
    if re.search(r"(吧|吗|呢|嘛|可能|应该|好像|似乎|不确定|记不清|大概|估计|应该是|好像是)", s):
        return ""
    if re.search(r"(请补充|请提供|麻烦|谢谢|还请|是什么|怎么样|如何|有没有|能不能|是否可以)", s):
        return ""
    # 引号是转述聊天原文（「问了"正确的""这个是拆装的"」），汇报里不写
    if re.search(r"[「」“”\"\']", s):
        return ""
    if re.search(r"(问了|我说|他说|说：|回复|告诉我|告诉说)", s):
        return ""
    # @ 提及（@YC-Amy-18023436527）不是备注内容
    s = re.sub(r"@\S+", "", s).strip()
    if not s or len(s) < 5:
        return ""
    # 转述供应商的话（「说明暂时没提供」「表示会补」）——要写成事实，不是转述。
    # 注意不能一刀切过滤「说明」，否则「说明书」「认证说明」这类正常词会被误杀。
    if re.search(r"(，说明|，表示|,说明|,表示|^说明|^表示|声称|回复说|答复说)", s):
        return ""
    # 模型的自我说明/归类解释（「（与上面5重复，整合）」「归2类」「关于X：」），不是备注
    if re.search(r"(重复|整合|归类|归\d类|上面\d|关于.{0,8}：|属于第\d类)", s):
        return ""
    # 模型的自检问句（「检查是否有其他未涉及类别：1」）
    if re.search(r"(检查是否|是否有其他|未涉及|是否有遗漏|还需确认是否)", s):
        return ""
    # 「关于XX，已经记录」= 模型的自我汇报，不是给运营看的备注
    if re.match(r"^关于", s) or re.search(r"(已经记录|已记录|已备注|已知悉)", s):
        return ""
    # 模型残留的标注：「-> 11字」「-> 没有」；以及「XX类 -> 没有」这种把规则标题写进备注的
    if "->" in s or "→" in s:
        cut = s.replace("→", "->").split("->")[0].strip()
        if not cut or len(cut) < 5:
            return ""
        s = cut
    # 结尾是「没有 / 无 / 不适用」= 这一类没问题，不该写进备注
    if re.search(r"(没有|暂无|不适用|无此项|不需要)$", s):
        return ""
    # 句子只是规则标题本身（含括号罗列），没有具体事实
    if re.search(r"（[^）]{6,}）", s) and not re.search(r"\d", s):
        return ""
    if re.search(r"(没看到|看不到|看不到具体)", s):
        return ""
    # 3) 疑问句
    if s.endswith("？") or s.endswith("?"):
        return ""
    # 4) 纯口语应答
    if re.fullmatch(r"[可以行好嗯对是没问题知道了好嘞有]{1,4}[，,。！!]?", s):
        return ""
    # 5) 只取第一句（到句号），避免把多句对话拼进来
    s = re.split(r"[。！!？?]", s)[0]
    s = s.split("；")[0].split(";")[0].strip()
    # 6) 去掉口语尾词
    s = re.sub(r"[，,、\s]*(可以要|可以|最好|也行|都行|也行吧|没问题|知道了|好的)[^，,。；;]*$", "", s).strip()
    s = re.sub(r"[，,。；;、]{2,}", "，", s).strip("，,。；;、 ")
    # 7) 长度：太短没信息，太长是原文堆砌
    if len(s) < 5 or len(s) > 45:
        return ""
    # 8) 必须像陈述：含判定词，或带型号/SKU
    has_judge = bool(re.search(r"(是|为|不含|支持|不支持|无|没有|无法|可以|需|固定|不固定|限制|额外|费用|通用|认证|尺寸|重量|包装|物流|发货|补货|价格)", s))
    has_sku = bool(re.search(r"[A-Za-z]{2,}[\-\d]{2,}", s))
    if not (has_judge or has_sku):
        return ""
    return s[:45]


def classify_note(text: str) -> int:
    """把一条备注归到 13 条规则里的一类（取第一个命中的规则号，都不中返回 0）。"""
    s = str(text or "")
    for no, _title, keys in NOTE_RULES:
        if any(k in s for k in keys):
            return no
    return 0


def _dist_cn(raw: str) -> str:
    key = _clean(raw)
    if not key:
        return ""
    for k, v in DIST_CN.items():
        if k in key:
            return v
    return key if "分销" in key else ""


def build_finish_report(
    *,
    batch_id: str,
    supplier_code: str,
    category_cn: str,
    distribution: str,
    sku_count: int,
    notes: list[str] | None = None,
    fmt: dict[str, Any] | None = None,
    country: str = "",
) -> dict[str, Any]:
    """按学到的格式拼出完成汇报文字。"""
    fmt = fmt or dict(DEFAULT_FORMAT)
    notes = list(notes or [])
    warnings: list[str] = []
    code = _clean(supplier_code)
    cat = _clean(category_cn)
    dist = _dist_cn(distribution)
    sep = fmt.get("sep", "，")
    batch_word = fmt.get("batch_word", "批次编号")
    sku_case = str(fmt.get("sku_case", "SKU"))
    note_prefix = fmt.get("note_prefix", "")
    note_number = fmt.get("note_number", "、")
    path_prefix = fmt.get("path_prefix", "")
    root = str(fmt.get("path_root") or NETDISK_ROOT)
    country_roots = fmt.get("country_roots") or {}
    if country and country in country_roots:
        root = country_roots[country]

    # SKU 数拿不到时写占位 N，不写「0 款」——0 款是没数据，不是真的零个
    sku_display = str(sku_count) if sku_count else "N"
    head_bits: list[str] = []
    if dist:
        head_bits.append(dist)
    else:
        # 分销类型必须去资料整理群确定；实在拿不到才留占位（并明确提示去群里确认）
        head_bits.append("（一部分销/二部分销，去资料整理群确认）")
        warnings.append("缺分销类型（去资料整理群确认是一部还是二部）")
    # 用户要求：这里写「供应商缩写：xxx」，不是光写代码
    if code:
        head_bits.append("供应商缩写：%s" % code)
    else:
        head_bits.append("供应商缩写：（待补）")
        warnings.append("缺供应商缩写")
    if cat:
        head_bits.append("%s新增%s款%s" % (cat, sku_display, sku_case))
    else:
        head_bits.append("（类目）新增%s款%s" % (sku_display, sku_case))
        warnings.append("缺类目")
    head = sep.join(b for b in head_bits if b)
    if batch_id:
        tail = "%s：%s" % (batch_word, batch_id)
        head = (head + sep + tail) if head else tail

    blocks = [head]
    # 备注：按 13 条规则归类，只列**有问题的条目**（规则号沿用，不重排）。
    # 用户要求：没问题/没特殊情况/没限制的不写；规则本身写死不能改。
    grouped: dict[int, list[str]] = {}
    unclassified: list[str] = []
    for note in notes:
        raw = str(note or "").strip()
        # 模型生成时已带分类号（"6.正文"），直接用那个号，不再关键词重判
        m_no = re.match(r"^(\d{1,2})[\.、]\s*(.+)$", raw)
        preset_no = 0
        if m_no:
            preset_no = int(m_no.group(1))
            raw = m_no.group(2)
        text = normalize_note_style(raw)
        if not text:
            continue
        no = preset_no if 1 <= preset_no <= 13 else classify_note(text)
        if no:
            grouped.setdefault(no, []).append(text)
        else:
            unclassified.append(text)
    note_rows: list[str] = []
    for no in sorted(grouped):
        # 同一规则下：只压掉「互相包含」的重复（「缺认证资料」被「缺认证资料--此产品无需认证资料」包含），
        # 不同 SKU / 不同事实的条目**都要保留**——之前只留最长一条，把
        # 「FY76945 缺链接认证」和「FY76946 缺尺寸图」合并成一条，信息丢了。
        texts = list(dict.fromkeys(grouped[no]))
        kept: list[str] = []
        for item in texts:
            dup_of = next((k for k in kept if item in k or k in item), None)
            if dup_of is None:
                kept.append(item)
            elif len(item) > len(dup_of):
                kept[kept.index(dup_of)] = item
        # 同类多个问题：**每条单独一行**（编号都写这一类），
        # 不拿「；」并成一行——真实汇报是一行一件事。
        for item in kept:
            note_rows.append("%d%s%s" % (no, note_number, item))
    # 归不进 13 类的，作为补充条目排在后面（编号从 14 起），不丢信息
    next_no = 14
    for text in dict.fromkeys(unclassified):
        note_rows.append("%d%s%s" % (next_no, note_number, text))
        next_no += 1
    if note_rows:
        blocks.append("备注：" + "\n" + "\n".join(note_rows))
    else:
        blocks.append("备注：无特殊情况")

    # 路径缺类目/缩写时用占位符，保证复制出来能一眼看出缺什么
    path = "%s\\%s\\%s" % (root.rstrip("\\/"), cat or "（类目待填）", code or "（缩写待填）")
    # 前缀统一成「路径：」（学到的格式里没有时也要有，不然最后一行裸路径看着像断了）
    blocks.append((path_prefix or "路径：") + path)
    if not cat:
        warnings.append("网盘路径缺类目")
    text = "\n".join(b for b in blocks if b)

    return {"text": text, "head": head, "notes": notes, "path": path,
            "warnings": warnings, "format": fmt}


def _report_note_samples(db_path: str | Path, limit: int = 6) -> list[str]:
    """从内部群最近的完成汇报里抽「备注」行，作为改写风格的样例。"""
    conn = _connect(db_path)
    if conn is None:
        return []
    marks = ",".join("?" * len(REPORT_ROOMS))
    rows = _rows(
        conn,
        f"SELECT raw_json FROM messages WHERE roomid IN ({marks})"
        " AND raw_json LIKE '%备注%' ORDER BY seq DESC LIMIT 120",
        REPORT_ROOMS,
    )
    out: list[str] = []
    for row in rows:
        raw = str(row[0] if not isinstance(row, dict) else row.get("raw_json") or "")
        txt = raw.replace("\\n", "\n")
        m = re.search(r"备注[：:](.{0,600})", txt, re.S)
        if not m:
            continue
        for line in re.split(r"\\n|\n", m.group(1)):
            line = line.strip()
            if re.match(r"^\d+[\.、]", line) and 6 <= len(line) <= 60:
                body = re.sub(r"^\d+[\.、]\s*", "", line)
                if body and body not in out:
                    out.append(body)
            if len(out) >= limit:
                return out
    return out


def _extract_model_text(resp: Any) -> str:
    """从模型返回里取正文；推理模型 content 为空时退回 reasoning_content 的末尾。"""
    if isinstance(resp, dict):
        choices = resp.get("choices") or []
        if not choices:
            return ""
        msg = choices[0].get("message") or {}
        text = str(msg.get("content") or "").strip()
        if text:
            return text
        reasoning = str(msg.get("reasoning_content") or "").strip()
        if reasoning:
            # 推理尾巴里通常是最终答案，取最后若干行
            tail = reasoning.splitlines()[-14:]
            return "\n".join(tail)
        return ""
    return str(resp or "").strip()


_NOTES_CACHE_FILE = "notes_cache.json"


def _notes_cache_load(reports_dir: Path) -> dict[str, Any]:
    try:
        return json.loads((reports_dir / _NOTES_CACHE_FILE).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _notes_cache_save(reports_dir: Path, cache: dict[str, Any]) -> None:
    try:
        (reports_dir / _NOTES_CACHE_FILE).write_text(
            json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    except Exception:
        pass


def generate_notes_from_messages(
    db_path: str | Path,
    batch_id: str,
    supplier_code: str,
    skus: list[str],
    samples: list[str],
    client: Any,
) -> list[str]:
    """直接从本批次聊天原文生成备注（按 13 条规则 + 真实汇报样例）。

    为什么不用 collect_batch_notes 的片段再改写：片段抽取本身过滤太狠，
    一个批次常常只剩 1~2 条，模型再改写就几乎空了。
    这里把供应商侧原文交给模型，按规则归类成备注，信息覆盖更全。
    """
    if client is None:
        return []
    msgs = _batch_messages(db_path, batch_id, supplier_code, skus)
    if not msgs:
        return []
    # 只取供应商/对方说的话（我方提问是「我们要什么」，不是备注内容）
    lines: list[str] = []
    for m in msgs[-120:]:
        if str(m.get("from") or "") in OUR_USERS:
            continue
        text = _strip_quote(str(m.get("text") or "")).strip()
        if not text or _is_noise(text) or len(text) > 300:
            continue
        lines.append(text)
    if not lines:
        return []
    sample_text = "\n".join(f"- {s}" for s in (samples or [])[:6]) or "- 包装为英文\n- FY76946无尺寸图"
    rules = "\n".join(f"{no}.{title}" for no, title, _k in NOTE_RULES)
    prompt = (
        "你是资料整理岗。下面是资料整理群里数据人员写「完成汇报备注」的真实样例：\n"
        f"{sample_text}\n\n"
        "备注要按这 13 类检查，只写**有问题的**（没问题的不写）：\n"
        f"{rules}\n\n"
        "现在给你这个批次供应商在群里说的话，请写出该批次的备注：\n"
        "要求：\n"
        "1. 每条 8~40 字，陈述语气，一句话一个事实；\n"
        "2. 不要出现「你/我们/请/谢谢/麻烦」，不要疑问句、不要猜测；\n"
        "3. 保留型号、SKU、数字、币种、物流商；\n"
        "4. 只要供货商说了事实就写进去，不要漏；纯寒暄/应答不写；\n"
        "5. 每行开头标出它属于第几类（如「1.包装为英文」）；\n"
        "6. 没有可写的内容就只输出「无」。\n\n"
        "供应商原话：\n" + "\n".join(f"- {ln}" for ln in lines[:80])
    )
    try:
        # max_tokens 必须给足：deepseek-v4-pro 是推理模型，先写 reasoning 再写 content，
        # 给 900 会被截断成 content 为空（踩过）。
        resp = client.chat([{"role": "user", "content": prompt}], model="deepseek-v4-flash-1017", max_tokens=16000, temperature=0.1)
        text = _extract_model_text(resp)
    except Exception:
        return []
    out: list[str] = []
    for ln in text.splitlines():
        ln = ln.strip(" -\t")
        if not ln or ln == "无":
            continue
        # **保留模型给的分类号**：模型按 13 类语义归类，比事后关键词匹配准。
        # 格式 "6.正文" → build_finish_report 看到带编号就直接用，不再重新归类。
        m = re.match(r"^(\d{1,2})[\.、]\s*(.+)$", ln)
        no, body = (int(m.group(1)), m.group(2).strip()) if m else (0, ln.strip())
        if no > 13:
            continue  # 14 以后是模型自己的补充说明，不要
        # 一行塞了多件事（≥3 个分号/顿号且超 30 字）→ 拆成多条，每条一件事
        parts = [x.strip() for x in re.split(r"[；;]", body) if x.strip()]
        if len(parts) > 1 and len(body) > 30:
            for part in parts:
                if 4 <= len(part) <= 60:
                    out.append(f"{no}.{part}" if 1 <= no <= 13 else part)
        elif 4 <= len(body) <= 60:
            out.append(f"{no}.{body}" if 1 <= no <= 13 else body)
    return out[:12]


def _intake_files_for_batch(db_path: str | Path, batch_id: str) -> list[dict[str, Any]]:
    """资料整理群里归属到本批次的文件。

    归属规则（2026-11-13 用户钦定）：群里两条「批次声明消息」之间（或紧贴声明前后）
    的文件，属于时间上离它最近的那条声明的批次——Member5dd52/Memberc3c0a 都是先发文件再发声明，
    或声明后紧跟文件，文件永远紧贴自己的声明。
    一次处理整个群的所有批次，所有批次共用同一套归属。
    """
    import sqlite3 as _sq

    out: list[dict[str, Any]] = []
    try:
        _tc = _sq.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        _tc.row_factory = _sq.Row
        # 1) 声明消息：含「编号：」的全部消息，从 raw_json 抽批次号
        decls: list[tuple[int, str]] = []   # (msgtime, batch_id)
        for _r in _tc.execute(
            "SELECT msgtime, raw_json FROM messages WHERE raw_json LIKE '%编号：%'"
            " OR raw_json LIKE '%编号:%' ORDER BY msgtime"
        ):
            _mt = int(_r["msgtime"] or 0)
            _mm = re.search(r"编号[:：]\s*([A-Za-z0-9\-]+)", str(_r["raw_json"] or ""))
            if _mt and _mm:
                decls.append((_mt, _mm.group(1).upper()))
        if not decls:
            _tc.close()
            return out
        _decl_times = [d[0] for d in decls]
        # 声明所在的群集合：**文件必须也在这些群里**才能按最近声明归属——
        # 否则 WKBZ 供应商群的文件（宁波诗趣-11.13.zip）会被错归到时间相近的 BMOG。
        _decl_rooms: set[str] = set()
        for _r in _tc.execute(
            "SELECT roomid, msgtime, raw_json FROM messages WHERE raw_json LIKE '%编号：%'"
            " OR raw_json LIKE '%编号:%' ORDER BY msgtime"
        ):
            _mm2 = re.search(r"编号[:：]\s*([A-Za-z0-9\-]+)", str(_r["raw_json"] or ""))
            if _mm2:
                _decl_rooms.add(str(_r["roomid"] or ""))

        # 2) 该群的文件消息：归属到时间最近的声明
        _room = ""
        _tc2 = _sq.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        _tc2.row_factory = _sq.Row
        target_upper = str(batch_id or "").upper()
        _room_marks = ",".join("?" * len(_decl_rooms))
        for _r in _tc2.execute(
            "SELECT mf.file_path, mf.file_name, m.msgtime, m.raw_json, m.roomid FROM media_files mf"
            " JOIN messages m ON mf.parent_msgid = m.msgid"
            " WHERE m.roomid IN (" + _room_marks + ") AND (mf.error IS NULL OR mf.error = '')"
            " ORDER BY m.msgtime",
            tuple(_decl_rooms),
        ):
            _mt = int(_r["msgtime"] or 0)
            if not _mt:
                continue
            # 最近声明：二分找声明时间
            import bisect as _bs

            i = _bs.bisect(_decl_times, _mt)
            _cands = []
            if i > 0:
                _cands.append((_mt - _decl_times[i - 1], decls[i - 1][1]))
            if i < len(_decl_times):
                _cands.append((_decl_times[i] - _mt, decls[i][1]))
            if not _cands:
                continue
            _delta, _bid = min(_cands, key=lambda x: x[0])
            if _delta > (86400 * 30 * (1000 if _mt > 10**12 else 1)):
                continue    # 距最近声明超过 30 天，不归属（广播/无关文件）
            if _bid != target_upper:
                continue
            _fp = str(_r["file_path"] or "")
            if not _fp:
                continue
            out.append({"path": _fp, "name": str(_r["file_name"] or "") or Path(_fp).name})
        _tc2.close()
        _tc.close()
    except Exception as _exc:
        print("[intake] 归属失败:", str(_exc)[:120])
    return out
def _read_doc_content(path: str | Path, max_chars: int = 1500) -> str:
    """真正打开文件读内容：xlsx 读参数行，docx 读回复文本，pdf 读前两页。"""
    suffix = Path(str(path)).suffix.lower()
    try:
        if suffix in {".xlsx", ".xls", ".et"}:
            from openpyxl import load_workbook

            wb = load_workbook(str(path), read_only=True, data_only=True)
            ws = wb.active
            lines = [f"工作表「{ws.title}」{ws.max_row}行×{ws.max_column}列，表头与前几行："]
            for i, row in enumerate(ws.iter_rows(min_row=1, max_row=8, values_only=True)):
                vals = [str(v)[:16] for v in row[:10] if v not in (None, "")]
                if vals:
                    lines.append("  " + " | ".join(vals))
            wb.close()
            return "\n".join(lines)[:max_chars]
        if suffix == ".docx":
            from docx import Document

            doc = Document(str(path))
            parts = [x.text.strip() for x in doc.paragraphs if x.text.strip()]
            if not parts:
                return ""
            return "文档内容：" + " / ".join(parts)[:max_chars]
        if suffix == ".pdf":
            import fitz

            doc = fitz.open(str(path))
            text = (doc[0].get_text() or "")[:600]
            doc.close()
            return (f"PDF 首页文本：{text}") if text.strip() else ""
    except Exception as exc:  # noqa: BLE001
        return f"（{suffix} 内容读取失败 {type(exc).__name__}）"
    return ""


# 追问 prompt 版本：改 prompt/模型/过滤逻辑时手动递增，让所有批次的缓存失效重生成
ASK_PROMPT_VER = "v4-dialog-context"


def _ask_source_hash(db_path: str | Path, batch_id: str, file_audit: list[dict[str, Any]]) -> str:
    """追问的「来源指纹」：prompt 版本 + 归属文件集合 + 最新消息 seq。变了才重新调模型（增量）。"""
    import hashlib as _hl
    import sqlite3 as _sq

    parts = [str(a.get("file_path") or a.get("name") or "") for a in (file_audit or [])]
    parts.sort()
    last_seq = ""
    try:
        _c = _sq.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        row = _c.execute("SELECT MAX(seq) FROM messages").fetchone()
        last_seq = str(row[0] or "")
        _c.close()
    except Exception:
        pass
    h = _hl.sha256()
    h.update((ASK_PROMPT_VER + "|" + "|".join(parts) + "||" + last_seq).encode("utf-8"))
    return h.hexdigest()[:24]


def get_supplier_ask_persisted(
    db_path: str | Path,
    batch_id: str,
    supplier_code: str,
    skus: list[str],
    file_audit: list[dict[str, Any]],
    samples: list[str],
    client: Any,
    store: Any = None,
    *,
    force: bool = False,
) -> tuple[str, bool]:
    """带持久化增量的追问生成。

    全量只跑一次；之后 source_hash（文件集合+最新消息）没变就直接用持久化结果，
    **不再调模型**。变了才重新生成并写回。
    返回 (summary, from_cache)。
    """
    _h = _ask_source_hash(db_path, batch_id, file_audit)
    if store is not None and not force:
        cached = store.get_ask_cache(batch_id)
        if cached and cached.get("source_hash") == _h and cached.get("summary"):
            return str(cached.get("summary") or ""), True
    _lines = generate_supplier_ask_from_context(
        db_path, batch_id, supplier_code, skus, file_audit, samples, client
    )
    if _lines:
        summary = "根据原始资料与群聊记录生成的追问：\n\n" + "\n".join(_lines)
    else:
        summary = ""
    if store is not None and _lines:
        store.set_ask_cache(batch_id, {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source_hash": _h,
            "summary": summary,
        })
    return summary, False


def generate_supplier_ask_from_context(
    db_path: str | Path,
    batch_id: str,
    supplier_code: str,
    skus: list[str],
    file_audit: list[dict[str, Any]],
    samples: list[str],
    client: Any,
) -> list[str]:
    """结合「原始资料解析结果 + 群聊供应商原话」生成相对应的追问。

    用户流程（2026-11-13）：AI 先看供应商提供了什么、群里承诺了什么，
    再生成追问——已提供且合规的不问，已承诺的记录跟进，只问真正缺的。
    刚被 @ 声明的批次（什么都没有）生成标准开场追问，绝不说「资料已齐备」。
    """
    if client is None:
        return []
    # 1) 文件面：供应商已经提供了什么
    provided: list[str] = []
    for a in (file_audit or [])[:40]:
        nm = str(a.get("name") or "")
        st = str(a.get("status") or "")
        kind = str(a.get("kind") or "")
        if kind == "junk":
            continue
        tag = {"pass": "已提供且合格", "fail": "已提供但不合格", "review": "已提供需人工确认"}.get(st, "已提供")
        if a.get("in_archive"):
            provided.append(f"{tag}：压缩包内 {nm}（{kind}）")
        else:
            provided.append(f"{tag}：{nm}（{kind}）")
    # 1.5) 资料整理群里的原始文件 + 真实内容（xlsx 参数、docx 回复）——以前从没打开过
    intake = _intake_files_for_batch(db_path, batch_id)
    # 只读前 5 个的内容：Excel/docx 逐个解析很慢，文件多的批次会拖到 1 分钟以上
    for f in intake[:5]:
        _p = str(f.get("path") or "")
        _nm = str(f.get("name") or "") or Path(_p).name
        if not _p or not Path(_p).exists():
            continue
        suffix = Path(_p).suffix.lower()
        if suffix in {".xlsx", ".xls", ".docx", ".pdf"}:
            content = _read_doc_content(_p)
            if content:
                provided.append(f"已提供（资料整理群）：{_nm}\n  内容：{content[:400]}")
        elif suffix in {".zip", ".rar", ".7z"}:
            provided.append(f"已提供（资料整理群）：{_nm}（压缩包，包内文件已逐个审核）")
    # 2) 话面：完整对话流（我方 + 供应商，保留顺序）——
    #    只有知道「我们问过什么、供应商答了什么」，才能判断该问什么不该问什么
    #    （2026-11-16 用户：拉进供应商群后要看上下文聊天信息确认追问）。
    msgs = _batch_messages(db_path, batch_id, supplier_code, skus)
    lines: list[str] = []
    for m in (msgs or [])[-120:]:
        text = _strip_quote(str(m.get("text") or "")).strip()
        if not text or _is_noise(text) or len(text) > 200:
            continue
        who = "我方" if str(m.get("from") or "") in OUR_USERS else "供应商"
        lines.append(f"[{who}] {text}")
    if not provided and not lines:
        # 什么都没有：标准开场追问（按 13 条规则的核心项）
        return [
            "请提供产品尺寸/重量（单位 in/LB，包装与产品分开）",
            "请提供 1:1 白底图与尺寸图（宽高需 >1000px）",
            "请说明价格：DDP 与一件代发（美元）",
            "请说明当前库存数量与补货计划",
            "请确认包装是否含中文、能否面单覆盖",
            "请确认 UPS/FedEx 能否指定",
        ]
    sample_text = "\n".join(f"- {s}" for s in (samples or [])[:5]) or "- 包装为英文\n- FY76946无尺寸图"
    rules = "\n".join(f"{no}.{title}" for no, title, _k in NOTE_RULES)
    prompt = (
        "你是资料整理岗。供应商刚在群里发了本批次资料（压缩包/Excel/文档），"
        "下面是系统对这些文件的解析结论，以及供应商在群里的原话。\n\n"
        "文件解析结论：\n" + "\n".join(f"- {x}" for x in provided[:30]) + "\n\n"
        "群聊对话记录（[我方] 是我们提的要求，[供应商] 是对方答复）：\n"
        + "\n".join(f"- {ln}" for ln in lines[:80]) + "\n\n"
        "核对规则（13 类，只对缺的和不合格的追问）：\n" + f"{rules}\n\n"
        "请生成「相对应的追问」，要求：\n"
        "1. **供应商已经提供且合格的，不要再问**；\n"
        "2. **供应商已经承诺的（如「参数表今天提供」），不要重复追问**，"
        "单独输出一行「已承诺待跟进：xxx」；\n"
        "2b. **供应商已明确答复「没有/无/做不到」的，不要再追问**，"
        "单独输出一行「供应商已确认无 XXX（YYYY-MM-DD 群内答复）」——"
        "例如供应商说「似乎没有1：1的尺寸图」，就输出"
        "「供应商已确认无 1:1 尺寸图（群内答复）」而不是继续追尺寸图；\n"
        "3. 已提供但不合格的（如缺尺寸图、含中文），针对该文件提具体追问；\n"
        "4. **核心项逐项核对**，在文件解析结论和供应商原话里都找不到的，逐项生成追问："
        "① 产品尺寸/重量（in/LB）② 1:1 白底图与尺寸图 ③ DDP 与一件代发价格 ④ 库存与补货计划 "
        "⑤ 包装是否含中文 ⑥ UPS/FedEx 能否指定 ⑦ 欧洲发货地与物流；\n"
        "5. 每行一条，8~40 字，陈述语气，不要「请」「谢谢」「麻烦」，不要疑问句；\n"
        "6. **逐条核对对话记录**：我方已经提过、供应商已明确答复的，不要再追问；"
        "我方提过但供应商没回应的，可以再追（换更具体的措辞）；"
        "双方都没提过的缺口，按规则新提；\n"
        "7. 没有任何缺口时输出「无」。\n"
        "只输出追问行，不要编号解释。"
    )
    try:
        # max_tokens 必须给足：推理模型先写 reasoning 再写 content，
        # BMOG 实测一次推理 14439 字符，2500 连推理都跑不完 → content 永远空。
        resp = client.chat([{"role": "user", "content": prompt}], model="deepseek-v4-flash-1017", max_tokens=16000, temperature=0.1)
        text = _extract_model_text(resp)
    except Exception:
        return []
    # 推理模型的 content 经常只有结论的一半，**推理全文里还有逐项分析的中文行**——
    # 把 reasoning 全文也纳入行扫描（过滤后去重），核心项漏掉就补全了。
    _raw_extra: list[str] = []
    try:
        if isinstance(resp, dict):
            _msg = (resp.get("choices") or [{}])[0].get("message") or {}
            _raw_extra = str(msg.get("reasoning_content") or "").splitlines()
    except Exception:
        _raw_extra = []
    all_lines = text.splitlines() + _raw_extra
    out: list[str] = []
    seen_lines: set[str] = set()
    model_says_no_gap = False
    for ln in all_lines:
        ln = ln.strip(" -\t")
        if not ln:
            continue
        # 模型明确判断「无新增缺口」：这是它的核对结论，如实返回（不是兜底）
        if re.fullmatch(r"无[。.。]?", ln.strip()):
            model_says_no_gap = True
            continue
        body = re.sub(r"^\d{1,2}[\.、\s]+", "", ln).strip()
        # 剥掉模型自加的字数标注（"(15)"）和英文尾巴（" etc."）——推理模型常见
        body = re.sub(r"\s*\([a-zA-Z0-9 ,\.]{1,20}\)\s*$", "", body).strip()
        body = re.sub(r"\s*(etc\.?|etc)$", "", body).strip().rstrip("，,、")
        if 4 <= len(body) <= 60:
            # 追问必须以中文为主：纯英文行、中英混杂推理行（Could include "..."）丢弃
            _cn = len(re.findall(r"[\u4e00-\u9fff]", body))
            if _cn == 0 or _cn < len(body) * 0.4:
                continue
            # prompt 回显（「核對規則（13 類...）」「[list]」）不是追问
            if re.search(r"(核[对對]规则|核[对對]規則|13\s*[类類]|\[list\]|只[对對]缺的)", body):
                continue
            # 英文开头的推理尾巴（But does "..." / Yes, ...）丢弃
            if re.match(r"^(But|And|Yes|No|So|Then|Wait|Hmm|Let|It\'s|This|The|First|Also|Now)\b", body):
                continue
            if body in seen_lines:
                continue
            seen_lines.add(body)
            out.append(body)
    if not out and model_says_no_gap:
        # 模型看完资料和群聊后明确说没有新增缺口：返回它的结论，而不是落到标准六项
        return ["AI 已核对供应商提供的资料与群聊记录：暂无新增缺口，无需追问。"]
    return out[:12]


def rewrite_notes_with_model(notes: list[str], samples: list[str], client: Any) -> list[str]:
    """把聊天里抽出的片段改写成「数据人员汇报备注」的语气（用真实汇报当样例）。

    失败或模型不可用时返回原列表，由 normalize_note_style 的规则兜底。
    """
    if not notes or client is None:
        return notes
    sample_text = "\n".join(f"- {s}" for s in (samples or [])[:6]) or "- 包装为英文\n- FY76946无尺寸图"
    prompt = (
        "下面是资料整理群里数据人员写完成汇报「备注」的真实样例：\n"
        f"{sample_text}\n\n"
        "现在请把下面这些从聊天里抽出来的片段，改写成同样风格的备注：\n"
        "要求：\n"
        "1. **一行只写一件事，不超过 25 字**；不同 SKU、不同问题必须分成不同行；\n"
        "2. 陈述语气，不要出现「你/我们/请/谢谢/麻烦」，不要疑问、不要猜测；\n"
        "3. 保留型号、SKU、数字、物流商、币种这些关键信息；\n"
        "4. **只要片段里有事实就保留，不要主动删减**；只有纯寒暄、纯应答、"
        "重复追问同一件事的，才合并或丢掉；\n"
        "5. **至少保留一半以上的条目**，确保信息不丢；\n"
        "6. 只输出改写后的条目，一行一条，不要编号，不要解释。\n\n"
        "待改写片段：\n" + "\n".join(f"- {n}" for n in notes[:12])
    )
    try:
        resp = client.chat([{"role": "user", "content": prompt}], model="deepseek-v4-flash-1017", max_tokens=2500, temperature=0.1)
        text = _extract_model_text(resp)
    except Exception:
        return notes
    lines = [re.sub(r"^[\-\d\.、\s]+", "", ln).strip() for ln in text.splitlines()]
    picked = [ln for ln in lines if 4 <= len(ln) <= 60]
    # 模型过度删减时回退：少于原文一半就不用它，避免把事实丢掉
    if len(picked) * 2 < len(notes):
        return notes
    return picked or notes


def generate_finish_report(db_path: str | Path, batch_id: str,
                           kdocs_rows: list[dict[str, Any]],
                           client: Any = None) -> dict[str, Any]:
    """对外入口：实时学格式 → 取本批次事实 → 抽本批次备注 → 组装。"""
    rows = kdocs_rows or []
    fields = dict(rows[0].get("fields") or {}) if rows else {}
    skus = [r.get("sku") for r in rows if r.get("sku")]
    bid = str(batch_id or "").strip()
    code = _clean(fields.get("供应商")) or _batch_code(bid)
    if code and not re.fullmatch(r"[A-Za-z0-9]{2,10}", code):
        # 供应商字段是中文全称时不能当缩写用
        code = _batch_code(bid)

    fmt = learn_report_format(db_path)
    meta = find_batch_meta(db_path, bid, code)
    cat = _clean(fields.get("类目") or fields.get("大类目")
                 or meta.get("category_cn"))
    dist = _clean(fields.get("分销类型") or meta.get("distribution"))
    if not dist:
        # 表里和元信息都没有时，去资料整理群的历史派活消息里学（用户要求必须确定）
        try:
            from .wecom_app_msg import find_distribution

            dist = find_distribution(db_path, bid)
        except Exception:
            dist = ""
    country = _clean(fields.get("国家"))
    notes = collect_batch_notes(db_path, bid, code, skus, fields, fmt)
    # 备注生成：优先「模型读原文按 13 条规则写」（覆盖全），失败再退回片段改写
    if client is not None:
        _samples = _report_note_samples(db_path)
        # 缓存：同一批次 6 小时内复用上次结果。推理模型每次输出条数会变（5 条 / 0 条都出现过），
        # 不缓存的话同一个人连点两次看到的备注都不一样，没法用。
        _reports = Path(db_path).parent.parent / "reports"
        _cache = _notes_cache_load(_reports)
        _key = f"{bid}"
        _hit = _cache.get(_key) or {}
        _fresh = False
        try:
            _fresh = bool(_hit.get("at")) and (
                time.time() - float(_hit.get("ts") or 0) < 6 * 3600
            )
        except Exception:
            _fresh = False
        if _fresh and _hit.get("notes"):
            notes = list(_hit["notes"])
        else:
            _model_notes = generate_notes_from_messages(db_path, bid, code, skus, _samples, client)
            # 少于 2 条认为不可靠：优先用上次缓存，其次回退规则结果
            # 门槛降到 1 条：模型有时只给 1 条（聊得少的批次），有就比没有强，
            # 而且会进缓存，6 小时内保持一致。
            if _model_notes and len(_model_notes) >= 1:
                notes = _model_notes
                _cache[_key] = {"notes": notes, "ts": time.time(),
                                "at": time.strftime("%Y-%m-%d %H:%M:%S")}
                _notes_cache_save(_reports, _cache)
            elif _hit.get("notes"):
                notes = list(_hit["notes"])
            elif notes:
                notes = rewrite_notes_with_model(notes, _samples, client)
    rep = build_finish_report(
        batch_id=bid, supplier_code=code, category_cn=cat,
        distribution=dist, sku_count=len(skus), notes=notes,
        fmt=fmt, country=country,
    )
    rep["supplier_code"] = code
    rep["supplier_name"] = meta.get("supplier_name", "")
    rep["meta_source"] = meta.get("source", "")
    rep["skus"] = skus
    return rep
