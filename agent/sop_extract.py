from __future__ import annotations

"""Evidence extraction for the 13-step SOP engine.

The extractor deliberately keeps every value attached to the message that
produced it.  It never invents a field: if a value cannot be found, the field
is reported as missing and becomes a question or a human gate.
"""

import json
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from .participants import ParticipantRegistry
from .sop_rules import (
    CN_RE,
    check_certification,
    check_color,
    check_dimensions,
    check_link,
    check_manual,
    check_packaging_language,
    check_price,
    check_sku,
    check_stock,
    check_weight,
    format_dimensions,
    format_weight,
    inspect_image,
    inspect_pdf,
    money,
    parse_dimensions,
    parse_weight,
    text,
    to_float,
)

SHANGHAI_SUFFIX = "+08:00"
URL_RE = re.compile(r"https?://[^\s，,。；;）)\]】]+", re.IGNORECASE)
# SKU 边界不能只用 \b：中文字符也属于 \w，所以「GSS87白底图」「示例批次格式」
# 里 \b 在中英文之间不成立，整群 SKU 会被提成空列表，批次和待办就都建不出来
# （2026-11-09 兰保斯群实测：15 条消息、4 个 SKU，extract_skus 返回 []）。
# 统一改成「前后不是字母数字」的判断，中文、空格、标点都能当边界。
_L = r"(?<![A-Za-z0-9])"
_R = r"(?![A-Za-z0-9])"
SKU_PATTERNS = (
    re.compile(_L + r"[A-Z]{2,6}-\d{3,6}(?:-[A-Za-z0-9]{2,12})*" + _R),
    # 字母-字母+数字 型，如 WKOB-OJW45 / MNMN-QF46 / BIMB-UNM47。
    # 前半段允许 1 个字母（Y-GN287）、也允许带数字（NDC5-J45、F6004-01），
    # 供应商代码本身常含数字，卡纯字母会整批漏掉。
    re.compile(_L + r"[A-Z]{1,6}\d{0,4}-[A-Z]{1,8}\d{1,4}" + _R),
    # 字母+数字 的短型号，如 GSS87 / F6004（供应商常这么写，紧跟中文）。
    # 两位数字起，太长或纯英文单词会被 stopwords 和下面的边界规则挡掉。
    re.compile(_L + r"[A-Z]{2,6}\d{2,6}" + _R),
    # 字母数字-字母 型，如 ISS655-FC（后半段没有数字，前面的规则都匹配不到）。
    re.compile(_L + r"[A-Z]{2,6}\d{1,4}-[A-Z]{1,8}" + _R),
    re.compile(_L + r"[A-Z]{2,5}\d{4,6}" + _R),
    re.compile(_L + r"[A-Z]\d{4,6}" + _R),
    re.compile(_L + r"\d{4}[A-Z]{2}" + _R),
    # 字母段+数字段+字母段 的混合型 SKU，如 OJWKXG64F / OJWFJUU52XA / ANBOX20W。
    # 要求至少两个字母段夹一个数字段，避免把普通英文单词或型号误认。
    re.compile(_L + r"[A-Z]{2,8}\d{1,4}[A-Z]{1,4}" + _R),
)
BATCH_TOKEN_RE = re.compile(r"\b[A-Z]{2,8}\d{6,8}\b")
SUPPLIER_CODE_RE = re.compile(r"\b[A-Z]{2,8}\b")
SKU_STOPWORDS = {
    "SKU", "DDP", "UPS", "FEDEX", "PDF", "JPG", "JPEG", "PNG", "EXCEL", "WORD",
    "ETL", "NSF", "UL", "CE", "ROHS", "FCC", "PO", "ETA", "CA", "TX", "US", "EU",
    "UK", "DE", "FR", "IT", "ES", "PL", "PT", "RO", "VAT", "RMB", "USD", "EUR",
    "GBP", "LTL", "FOB", "CIF", "MOQ", "OEM", "ODM", "WPS", "AI", "API", "URL",
    "HTTP", "HTTPS", "WWW", "COM", "CN", "INC", "LTD", "CO", "LLC",
}
COLOR_WORDS = ("黑色", "白色", "灰色", "银色", "金色", "蓝色", "红色", "绿色", "棕色", "米色", "透明", "black", "white", "grey", "gray", "silver", "gold", "blue", "red", "green", "brown", "beige")
CHANGE_KEYWORDS = ("更新", "变动", "调整", "涨价", "降价", "价格", "材质", "补货", "到货", "上架", "断货", "缺货", "恢复")
CERT_KEYWORDS = ("UL", "ETL", "CE", "NSF", "ROHS", "FCC", "认证", "检测", "质检", "Extraction", "证书")
MANUAL_KEYWORDS = ("说明书", "manual", "instruction", "安装指南")
BANK_KEYWORDS = ("bank", "银行", "收款", "account", "汇款")

FIELD_LABELS = {
    "supplier_name": "供应商中文全称",
    "payment_account": "有效收款账号",
    "cooperation": "合作/收款/发货确认",
    "shipping_method": "发货与物流方式",
    "product_dimensions": "产品尺寸",
    "package_dimensions": "包装尺寸",
    "net_weight": "净重",
    "gross_weight": "毛重",
    "stock": "库存",
    "replenishment_plan": "补货计划",
    "pickup_ddp_price": "自提 DDP 价格",
    "dropship_price": "一件代发价格",
    "unit_price": "产品单价",
    "freight": "物流费/运费",
    "product_link": "产品链接",
    "product_color": "产品颜色",
    "packaging_language": "包装语言",
    "certifications": "认证",
    "manual_path": "说明书",
    "image_paths": "图片",
    "category": "类目",
    "region": "国家/区域",
    "platform": "平台",
}


# ---------------------------------------------------------------------------
# Directory / message helpers
# ---------------------------------------------------------------------------


def load_supplier_directory(settings: Any) -> dict[str, Any]:
    data = json.loads(Path(settings.participants_path).read_text(encoding="utf-8"))
    by_code: dict[str, dict[str, Any]] = {}
    by_person: dict[str, dict[str, Any]] = {}
    by_wecom: dict[str, dict[str, Any]] = {}
    by_alias: dict[str, dict[str, Any]] = {}
    for item in data.get("suppliers") or []:
        record = dict(item)
        code = str(record.get("supplier_code") or "").strip().upper()
        if code:
            by_code[code] = record
        person_id = str(record.get("id") or "").strip()
        if person_id:
            by_person[person_id] = record
        wecom = str(record.get("wecom_userid") or "").strip()
        if wecom:
            by_wecom[wecom] = record
        for alias in [record.get("name"), *(record.get("aliases") or [])]:
            key = str(alias or "").strip().casefold()
            if key:
                by_alias[key] = record

    # 员工在页面中从开发私聊得到中文全称后，写入 team.db。把这份
    # 对照表合并进本次 SOP 运行的供应商目录；它不改变参与者身份，只
    # 为“批次代码 → 群名称/供应商名称”匹配提供人工确认过的线索。
    team_db = Path(settings.db_path).with_name("team.db")
    try:
        with sqlite3.connect(str(team_db)) as conn:
            alias_rows = conn.execute(
                "SELECT supplier_code, supplier_name FROM supplier_aliases "
                "WHERE trim(supplier_code) <> '' AND trim(supplier_name) <> ''"
            ).fetchall()
    except (OSError, sqlite3.Error):
        alias_rows = []
    for raw_code, raw_name in alias_rows:
        code = str(raw_code or "").strip().upper()
        name = str(raw_name or "").strip()
        if not code or not name:
            continue
        record = by_code.get(code)
        if record is None:
            record = {"supplier_code": code, "name": name, "aliases": [name]}
            by_code[code] = record
        else:
            record.setdefault("supplier_code", code)
            aliases = list(record.get("aliases") or [])
            if name not in aliases:
                aliases.append(name)
            record["aliases"] = aliases
            if not str(record.get("name") or "").strip():
                record["name"] = name
        by_alias[name.casefold()] = record
    return {
        "raw": data,
        "by_code": by_code,
        "by_person": by_person,
        "by_wecom": by_wecom,
        "by_alias": by_alias,
        "current_user": data.get("current_user") or {},
    }


def flatten_messages(classification: dict[str, Any]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, Any]] = []
    for conversation in classification.get("conversations") or []:
        for message in conversation.get("messages") or []:
            key = (str(message.get("source_msgid") or ""), str(message.get("path") or "$"))
            if key in seen:
                continue
            seen.add(key)
            item = dict(message)
            item["_conversation_id"] = conversation.get("conversation_id")
            item["_display_name"] = conversation.get("display_name")
            item["_channel"] = conversation.get("channel")
            item["_kind"] = conversation.get("kind")
            item["_participants"] = conversation.get("participants") or []
            # 群消息补回 roomid：conversation_id 形如 group:<roomid>。
            # 少了它，_batch_messages 无法区分「本群消息」与「其他群/私聊」，
            # 会把所有含 SKU 的消息都并进每个批次。
            if not item.get("roomid"):
                cid = str(conversation.get("conversation_id") or "")
                if cid.startswith("group:"):
                    item["roomid"] = cid.split(":", 1)[1]
            result.append(item)
    return result


def normalize_text(value: object) -> str:
    raw = str(value or "")
    raw = raw.replace("<br>", "\n").replace("<br/>", "\n").replace("&nbsp;", " ")
    raw = re.sub(r"<[^>]+>", " ", raw)
    return re.sub(r"[ \t]+", " ", raw).strip()


def answer_text(value: object) -> str:
    """Strip quoted questions so a reply is not mistaken for an answer.

    WeCom quote/reply messages look like ``「对方：问题」---- 回答``.  Keeping
    the quoted part would make "是否含中文？" look like a packaging-language
    answer.  This helper keeps only the reply body.
    """
    raw = normalize_text(value)
    raw = re.sub(r"「[^」]{0,4000}」", " ", raw, flags=re.S)
    raw = re.sub(r'"[^"]{0,4000}"', " ", raw, flags=re.S)
    raw = re.sub(r"^[-—\s]{3,}$", " ", raw, flags=re.M)
    return re.sub(r"\s+", " ", raw).strip()


def is_internal_conversation(conversation: dict[str, Any]) -> bool:
    roles = {person.get("role") for person in conversation.get("participants") or []}
    return bool(roles) and "supplier" not in roles and "unknown" not in roles


def is_internal_notification_group(conversation: dict[str, Any]) -> bool:
    """Detect an employee-only update/notification group.

    The archive does not carry group names, so this uses sender roles plus
    announcement language.  A real supplier group has supplier members or a
    large share of non-employee senders and is not filtered.
    """
    messages = conversation.get("messages") or []
    if not messages:
        return False
    roles = Counter(str((message.get("sender") or {}).get("role") or "unknown") for message in messages)
    if roles.get("supplier", 0) > 0:
        return False
    employee_ratio = roles.get("employee", 0) / max(1, len(messages))
    joined = "\n".join(normalize_text(message.get("text") or "") for message in messages)
    announcement = bool(re.search(r"更新|请注意|库存|价格|上架|补货|通知", joined))
    return employee_ratio >= 0.75 and announcement


def message_evidence(message: dict[str, Any], limit: int = 220) -> dict[str, Any]:
    return {
        "msgid": message.get("source_msgid"),
        "path": message.get("path"),
        "time": message.get("time"),
        "sender": (message.get("sender") or {}).get("name") or "",
        "role": (message.get("sender") or {}).get("role") or "unknown",
        "conversation_id": message.get("_conversation_id"),
        "conversation": message.get("_display_name"),
        "text": normalize_text(message.get("text") or "")[:limit],
    }


# ---------------------------------------------------------------------------
# Batch detection
# ---------------------------------------------------------------------------


ASSIGN_RE = re.compile(
    r"(?P<dist>[一二]部分销)\s*[，,]\s*(?P<code>[A-Z]{2,8})\s*[，,]\s*"
    r"(?P<category>[\u4e00-\u9fff]{0,8}?)新增\s*(?P<count>\d+)\s*款\s*SKU\s*[，,]\s*"
    r"(?:批次)?编号\s*[：:]\s*(?P<batch>[A-Z]{2,8}\d{6,8})",
    re.IGNORECASE,
)
ASSIGN_RE_ALT = re.compile(
    r"(?P<code>[A-Z]{2,8})\s*[，,]\s*(?P<category>[\u4e00-\u9fff]{0,8}?)新增\s*(?P<count>\d+)\s*款\s*SKU\s*[，,]\s*"
    r"(?:批次)?编号\s*[：:]\s*(?P<batch>[A-Z]{2,8}\d{6,8})",
    re.IGNORECASE,
)
SUPPLIER_BATCH_RE = re.compile(
    # 用户实际在群里发的模版长这样（2026-11-05 确认）：
    #   供应商：示例供应商  批次：DEMO20260101
    # 原来只认「供应商：X，批次编号：X」这种带逗号、带「批次」二字的写法，
    # 用户真正的模版一条都匹配不上，批次全丢。
    # 供应商代码允许带数字（LD00 / T3832 / F6004 这类真实代码都含数字）。
    r"供应商\s*[：:]\s*(?P<supplier>[^\s，,；;\n]{2,40})\s*[，,]?\s*"
    r"(?:批次)?编号\s*[：:]\s*(?P<batch>[A-Za-z][A-Za-z0-9]{2,16}?\d{4,10})"
)


def extract_skus(value: str, batch_no: str = "") -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for pattern in SKU_PATTERNS:
        for match in pattern.findall(value or ""):
            token = str(match).strip().strip(".,;，。；")
            upper = token.upper()
            if not token or upper in SKU_STOPWORDS:
                continue
            if batch_no and upper == batch_no.upper():
                continue
            if BATCH_TOKEN_RE.fullmatch(upper):
                continue
            if re.fullmatch(r"(19|20)\d{2}", token):
                continue
            if re.fullmatch(r"T\d{4}", upper):
                # Giga warehouse codes (T0001 UK, T0002 DE, ...), not SKUs.
                continue
            if re.fullmatch(r"(ISO|GB|EN|UL|JIS|ANSI|DIN|BS|ASTM|SASO|CE)\d{2,6}", upper):
                # 标准号（ISO9001、GB4706…）不是 SKU，别拿去建批次。
                continue
            key = upper.casefold()
            if key in seen:
                continue
            seen.add(key)
            found.append(token)
    pruned = _prune_prefix_skus(found)
    # 去掉「被更长 SKU 包含」的碎片：Y-GN287 会同时提出 XE843、SS-II5276 会提出 ZZ1832，
    # 不去掉的话一个 SKU 会被建成两个批次。
    return [t for t in pruned
            if not any(o != t and o.upper().endswith(t.upper()) for o in pruned)]


def _prune_prefix_skus(values: list[str]) -> list[str]:
    """Remove ``YC-6822-DO`` when ``SKU-DEMO-1001-A`` is present."""
    lowered = [value.casefold() for value in values]
    result: list[str] = []
    for index, value in enumerate(values):
        is_prefix = any(
            index != other and lowered[other].startswith(lowered[index] + "-")
            for other in range(len(values))
        )
        if not is_prefix:
            result.append(value)
    return result


def _is_example_text(value: str) -> bool:
    return bool(re.search(r"模版|模板|示例|例如|example", value or "", re.IGNORECASE))


# 我们生成给人工复制发送的「追问模版」特征。整批汇总以「麻烦协助确认以下信息」
# 开头、以「请按以上项目逐条回复，谢谢。」结尾；单条 note 里带「（涉及：SKU）」。
# 这些消息是**我方发出的提问**，里面出现的 SKU 只是「在问哪个 SKU」，
# 不是供应商给的数据。若拿它去扫 SKU / 建批次，会凭空造出
# 「UNASSIGNED-CNBC-W46」这类占位批次和待办（2026-11-06 实测复现）。
_QUESTION_DRAFT_MARKERS = (
    "麻烦协助确认以下信息",
    "收到后我们马上安排整理",
    "（涉及：", "（涉及:", "(涉及：", "(涉及:",
)


def _is_our_question_draft(message: dict[str, Any]) -> bool:
    """判断这条消息是不是我们自己复制发出去的追问模版。

    只在我方（非供应商）消息上生效，供应商偶尔说「麻烦提供…」不会被误杀。
    """
    text = normalize_text(message.get("text") or "")
    if not text:
        return False
    sender = message.get("sender") or {}
    if str(sender.get("role") or "") == "supplier":
        return False
    if any(marker in text for marker in _QUESTION_DRAFT_MARKERS):
        return True
    return bool(re.search(r"麻烦(?:提供|确认|补一下|再补|协助|帮忙|补充|问一下)", text))


def detect_batch_assignments(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    batches: dict[str, dict[str, Any]] = {}

    def add_evidence(item: dict[str, Any], message: dict[str, Any]) -> None:
        evidence = message_evidence(message)
        if evidence not in item["evidence"]:
            item["evidence"].append(evidence)
        if normalize_text(message.get("text") or "") not in item["notes"]:
            item["notes"].append(normalize_text(message.get("text") or ""))
    for message in messages:
        raw = normalize_text(message.get("text") or "")
        if not raw:
            continue
        # The SOP itself contains a "template" example (FAJH20260819).  It is
        # not a live batch and must never become a task.
        if _is_example_text(raw):
            continue
        matches: list[re.Match[str]] = []
        # SUPPLIER_BATCH_RE 是「*部分销 供应商：XXX 编号：XXX20261102」这种真实写法的规则，
        # 之前只定义没接进循环，导致开发按标准格式发的声明一条都识别不到
        # （2026-11-09 GBSUC20000104 实测：声明在群里、待办为空）。
        for pattern in (ASSIGN_RE, ASSIGN_RE_ALT, SUPPLIER_BATCH_RE):
            matches.extend(pattern.finditer(raw))
        # 一条消息里出现 ≥2 个批次编号 = 开发在批量指派「这几个批次开始整理」，
        # 实际资料在各自的供应商群里，不能把这些批次绑到当前群——
        # 绑过来会把当前群别人的 SKU 全算进去（2026-11-09 WKYW20000114 串了 VIKV 实测）。
        # 注意要按「消息里出现的批次编号个数」判断，不能用 ASSIGN_RE 的匹配数：
        # 这种指派消息写法不标准，ASSIGN_RE 只会匹配到其中一个。
        if len(set(BATCH_TOKEN_RE.findall(raw.upper()))) >= 2:
            continue
        for match in matches:
            batch_no = match.group("batch").upper()
            mdict = match.groupdict()
            # 供应商代码：优先用正则里的 code；SUPPLIER_BATCH_RE 给的是 supplier（可能是
            # 代码也可能是中文名），拿不到就从批次号前缀提（GBSUC20000104 → GBSUC）。
            code_val = str(mdict.get("code") or "").upper()
            if not code_val:
                sup = str(mdict.get("supplier") or "").strip()
                if re.fullmatch(r"[A-Za-z][A-Za-z0-9]{1,15}", sup):
                    code_val = sup.upper()
                else:
                    prefix = re.match(r"([A-Za-z]{2,8})", batch_no)
                    code_val = prefix.group(1).upper() if prefix else ""
            item = batches.setdefault(batch_no, {
                "batch_id": batch_no,
                "batch_no": batch_no,
                "supplier_code": code_val,
                "category": str(mdict.get("category") or ""),
                "distribution": mdict.get("dist") or "",
                "provided_sku_count": int(mdict.get("count") or 0),
                "notes": [],
                "evidence": [],
                "source_msgid": message.get("source_msgid"),
                "source_time": message.get("time"),
                "roomid": message.get("roomid") or "",
            })
            add_evidence(item, message)
        # Supplier + batch assignment with no SKU count.
        for match in SUPPLIER_BATCH_RE.finditer(raw):
            batch_no = match.group("batch").upper()
            item = batches.setdefault(batch_no, {
                "batch_id": batch_no,
                "batch_no": batch_no,
                "supplier_code": batch_no[: max(2, len(batch_no) - 8)].upper(),
                "category": "",
                "distribution": "",
                "provided_sku_count": 0,
                "notes": [],
                "evidence": [],
                "source_msgid": message.get("source_msgid"),
                "source_time": message.get("time"),
                "roomid": message.get("roomid") or "",
            })
            item.setdefault("supplier_name_hint", match.group("supplier").strip())
            add_evidence(item, message)
        # A bare batch token is only a weak candidate; keep it if it has a
        # supplier-like prefix and appears near "SKU" or "批次".
        for token in BATCH_TOKEN_RE.findall(raw):
            if token.upper() in batches:
                continue
            if not re.search(r"SKU|批次|编号|新增|分销", raw, re.IGNORECASE):
                continue
            prefix = re.match(r"[A-Z]{2,8}", token.upper())
            if not prefix:
                continue
            batches[token.upper()] = {
                "batch_id": token.upper(),
                "batch_no": token.upper(),
                "supplier_code": prefix.group(0),
                "category": "",
                "distribution": "",
                "provided_sku_count": 0,
                "notes": [raw],
                "evidence": [message_evidence(message)],
                "source_msgid": message.get("source_msgid"),
                "source_time": message.get("time"),
                "roomid": message.get("roomid") or "",
            }
    return sorted(batches.values(), key=lambda item: item.get("source_time") or "")


def group_roomid(conversation: dict[str, Any]) -> str:
    cid = str(conversation.get("conversation_id") or "")
    return cid.split("group:", 1)[1] if cid.startswith("group:") else ""


def assign_group(
    batch: dict[str, Any],
    conversations: list[dict[str, Any]],
    directory: dict[str, Any],
) -> dict[str, Any]:
    supplier_code = str(batch.get("supplier_code") or "").upper()
    supplier_record = directory["by_code"].get(supplier_code)
    supplier_person_id = str((supplier_record or {}).get("id") or "")
    supplier_wecom = str((supplier_record or {}).get("wecom_userid") or "")
    supplier_name = str((supplier_record or {}).get("name") or "").strip()
    supplier_names = [supplier_name] + [
        str(item or "").strip() for item in ((supplier_record or {}).get("aliases") or [])
    ]
    name_variants = []
    for candidate in supplier_names:
        if not candidate:
            continue
        name_variants.append(candidate)
        for suffix in ("有限责任公司", "有限公司", "公司"):
            if candidate.endswith(suffix) and len(candidate) > len(suffix):
                name_variants.append(candidate[:-len(suffix)])
    best: tuple[int, dict[str, Any] | None, list[str]] = (0, None, [])
    for conversation in conversations:
        if conversation.get("channel") != "group":
            continue
        roomid = group_roomid(conversation)
        if not roomid:
            continue
        participants = conversation.get("participants") or []
        person_ids = {str(person.get("id") or "") for person in participants}
        wecom_ids = {str(person.get("name") or "") for person in participants}
        has_supplier_member = any(str(person.get("role") or "") == "supplier" for person in participants)
        has_known_supplier_wecom = bool(supplier_wecom and supplier_wecom in wecom_ids)
        display_name = normalize_text(conversation.get("display_name") or "")
        display_folded = display_name.casefold()
        name_match = bool(supplier_name and any(
            variant.casefold() in display_folded for variant in name_variants if variant
        ))
        code_match = bool(supplier_code and re.search(
            rf"(?<![A-Za-z0-9]){re.escape(supplier_code)}(?![A-Za-z0-9])",
            display_name, flags=re.IGNORECASE
        ))
        if not has_supplier_member and not has_known_supplier_wecom and not name_match and not code_match:
            # An internal operations group may mention a supplier code and even
            # the batch number.  It is not the supplier conversation and must
            # never receive supplier questions.
            continue
        score = 0
        evidence: list[str] = []
        if code_match:
            score += 25
            evidence.append(f"群名称包含已确认供应商代码 {supplier_code}")
        if name_match:
            score += 20
            evidence.append(f"群名称包含已确认供应商名称 {supplier_name}")
        if supplier_person_id and supplier_person_id in person_ids:
            score += 20
            evidence.append(f"群成员包含供应商 {supplier_record.get('name')}（{supplier_person_id}）")
        if supplier_wecom and supplier_wecom in wecom_ids:
            score += 15
            evidence.append(f"群成员包含供应商 userid {supplier_wecom}")
        texts = [normalize_text(message.get("text") or "") for message in conversation.get("messages") or []]
        joined = "\n".join(texts)
        if batch.get("batch_no") and batch["batch_no"] in joined:
            score += 10
            evidence.append(f"群消息出现批次号 {batch['batch_no']}")
        if supplier_code and re.search(rf"\b{re.escape(supplier_code)}\b", joined):
            score += 5
            evidence.append(f"群消息出现供应商代码 {supplier_code}")
        sku_hits = 0
        for sku in batch.get("skus") or []:
            if sku and sku.lower() in joined.lower():
                sku_hits += 1
        if sku_hits:
            score += sku_hits * 3
            evidence.append(f"群消息出现 {sku_hits} 个批次 SKU")
        if score > best[0]:
            best = (score, conversation, evidence)
    if best[1] is None or best[0] < 3:
        return {"score": best[0], "conversation": None, "roomid": "", "evidence": best[2]}
    conversation = best[1]
    return {
        "score": best[0],
        "conversation": conversation,
        "roomid": group_roomid(conversation),
        "evidence": best[2],
    }


def build_batches(
    classification: dict[str, Any],
    messages: list[dict[str, Any]],
    directory: dict[str, Any],
) -> list[dict[str, Any]]:
    batches = detect_batch_assignments(messages)
    conversations = classification.get("conversations") or []
    assigned_rooms: set[str] = set()
    for batch in batches:
        batch["skus"] = extract_skus("\n".join(batch.get("notes") or []), batch.get("batch_no") or "")
        assignment = assign_group(batch, conversations, directory)
        batch.update({
            "roomid": assignment["roomid"],
            "conversation_id": (assignment["conversation"] or {}).get("conversation_id"),
            "group_evidence": assignment["evidence"],
            "group_score": assignment["score"],
        })
        # 注意：这里不再用「群里只有内部成员发言」来判定内部群。
        #
        # 原因（2026-11-05 业务确认）：系统的群信息只有发言记录，没有群成员列表。
        # 正常建群流程是「开发建群 → 拉 01 进去 → 拉供应商」，供应商往往过一阵
        # 才说话。按「没人外部发言就算内部群」判断，会把刚建好的供应商群误杀，
        # 批次直接丢掉，业务上完全没法接受。
        #
        # 可靠的判据是「一个群里混了 3 家以上不同供应商的批次」——那才是开发
        # 在里面统一发批次分配的内部工作群，见下面的 mixed 判定。
        if assignment["roomid"]:
            assigned_rooms.add(assignment["roomid"])
        if assignment["conversation"]:
            group_text = "\n".join(
                normalize_text(message.get("text") or "")
                for message in assignment["conversation"].get("messages") or []
                if not _is_example_text(normalize_text(message.get("text") or ""))
                and not _is_our_question_draft(message)
            )
            group_skus = extract_skus(group_text, batch.get("batch_no") or "")
            merged = _prune_prefix_skus(list(dict.fromkeys([*(batch.get("skus") or []), *group_skus])))
            batch["skus"] = merged
            if group_skus:
                batch.setdefault("group_evidence", []).append(f"群聊消息识别到 SKU：{', '.join(group_skus[:10])}")

    # Create one unassigned batch per supplier group that has a supplier
    # participant or recognizable SKUs but no explicit batch assignment.
    #
    # 多供应商混群（内部工作群）判定：一个群里出现 3 个以上不同供应商的批次，
    # 说明这是开发在里面发批次分配的内部群，不是某一家供应商的群。
    # 这类批次一律丢弃，不生成任务（用户 2026-11-05 明确：内部群的活不做）。
    mixed: dict[str, set[str]] = {}
    for batch in batches:
        rid = str(batch.get("roomid") or "")
        code = str(batch.get("supplier_code") or "")
        if rid and code:
            mixed.setdefault(rid, set()).add(code)
    # 同群出现 ≥3 家供应商的批次 = 开发发声明的内部工作群。
    # 这类群的消息不能拿来当某一家的资料（否则 SKU 会串成全库的，实测一次
    # 把 35 个不相干 SKU 挂到同一个批次上），但**声明本身**是新批次的线索，
    # 所以下面只保留最近 24 小时内的这类批次，见最终过滤。
    internal_rooms = {rid for rid, codes in mixed.items() if len(codes) >= 3}
    for batch in batches:
        rid = str(batch.get("roomid") or "")
        if rid in internal_rooms:
            batch["roomid"] = ""
            batch["conversation_id"] = None
            batch["internal_group"] = True
            batch["group_evidence"] = list(batch.get("group_evidence") or []) + [
                f"该群含 {len(mixed[rid])} 家供应商批次，判定为内部工作群，批次丢弃不生成任务"
            ]
    for conversation in conversations:
        if conversation.get("channel") != "group":
            continue
        roomid = group_roomid(conversation)
        if not roomid or roomid in assigned_rooms or is_internal_conversation(conversation) or is_internal_notification_group(conversation):
            continue
        participants = conversation.get("participants") or []
        supplier_person = next((person for person in participants if person.get("role") == "supplier"), None)
        supplier_record = None
        if supplier_person:
            supplier_record = directory["by_person"].get(str(supplier_person.get("id") or ""))
            if not supplier_record:
                supplier_record = directory["by_wecom"].get(str(supplier_person.get("name") or ""))
        texts = "\n".join(
            normalize_text(message.get("text") or "")
            for message in conversation.get("messages") or []
            if not _is_example_text(normalize_text(message.get("text") or ""))
            and not _is_our_question_draft(message)
        )
        skus = extract_skus(texts)
        if not supplier_record and not skus:
            continue
        batch_no = next((token for token in BATCH_TOKEN_RE.findall(texts)), "")
        if batch_no and batch_no.upper() not in {item["batch_id"] for item in batches}:
            batch_id = batch_no.upper()
        else:
            batch_id = "UNASSIGNED-" + (skus[0].upper() if skus else roomid[-8:])
        batch = {
            "batch_id": batch_id,
            "batch_no": batch_no.upper() if batch_no else "",
            "unassigned": True,
            "supplier_code": str((supplier_record or {}).get("supplier_code") or ""),
            # 没有供应商档案时退回群名：正式群名一般含供应商名（如「示例企业&PMZV广东企盟」），
            # 私聊里提到这个名字就能归属到本批次。占位名「群聊 xxx」没有信息量，丢弃。
            "supplier_name_hint": str(
                (supplier_record or {}).get("supplier_name")
                or (
                    conversation.get("display_name")
                    if not str(conversation.get("display_name") or "").startswith("群聊")
                    else ""
                )
                or ""
            ),
            "category": "",
            "distribution": "",
            "provided_sku_count": 0,
            "notes": ["未找到明确批次分配消息，按群聊成员和 SKU 建立待确认任务"],
            "evidence": [message_evidence(message) for message in (conversation.get("messages") or [])[:3]],
            "source_time": conversation.get("first_time"),
            "roomid": roomid,
            "conversation_id": conversation.get("conversation_id"),
            "group_evidence": ["群聊包含供应商成员" if supplier_person else "群聊出现 SKU，但供应商身份待确认"],
            "group_score": 0,
            "skus": skus,
        }
        batches.append(batch)
    # 内部工作群的批次一律丢弃，不生成任何任务。
    # 这类群是开发在里面发「供应商：XXX 编号：XXX」做批次分配的，
    # 群里全是自己人，没有供应商会话可供追问，产生的待办只会挂在
    # 一个错误的群上（历史上出现过「内部群挂 200 条待办」）。
    # 真正的供应商群建好、在群里重新分配后，批次会自然重新出现。
    # 2026-11-09 用户要求：开发在内部群（资料整理群 / 运营部-后端）发的
    # 「一部分销 供应商：GBSUC 编号：GBSUC20000104」是**新批次的唯一来源**，
    # 原来这里把 internal_group 整批丢弃，导致新批次永远进不了系统。
    # 改为保留：roomid 已置空，待办会挂「未定位供应商群」，等供应商群补资料。
    # 只保留最近 7 天的，避免把历史内部群消息再次翻成几百条噪音。
    import time as _time

    def _ts(value: Any) -> float:
        v = str(value or "").strip()
        if not v:
            return 0.0
        if v.replace(".", "", 1).isdigit():
            n = float(v)
            return n / 1000 if n > 10 ** 12 else n
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S"):
            try:
                return _time.mktime(_time.strptime(v, fmt))
            except Exception:
                continue
        return 0.0

    now = _time.time()
    kept: list[dict[str, Any]] = []
    for b in batches:
        if not b.get("internal_group"):
            kept.append(b)
            continue
        # 内部群的历史声明全部丢弃（用户早前明确「内部群的活不做」，且会把
        # 老批次重新翻成几百条噪音）；只保留最近 24 小时内的，作为新批次线索，
        # 等供应商群补资料。SKU 不从内部群取（见 _batch_messages 的过滤）。
        # 时间取 msgid 里的毫秒戳（企微 msgid 形如 1234_1793927190265_external），
        # source_time 的格式不固定，解析不可靠。
        mid = str(b.get("source_msgid") or "")
        mt = re.search(r"_(\d{13})", mid)
        msg_ts = int(mt.group(1)) / 1000 if mt else _ts(b.get("source_time"))
        # 7 天窗口：周一批的活可能上周五就发了（GBSUC 就是周五 17:46 发的），
        # 卡 24 小时会把它漏掉；再往前的老批次仍丢弃，避免翻出几百条历史噪音。
        if now - msg_ts <= 7 * 86400:
            b["group_evidence"] = list(b.get("group_evidence") or []) + [
                "内部群里的新批次声明，作为线索保留，资料等供应商群补"
            ]
            kept.append(b)
    return kept


# ---------------------------------------------------------------------------
# Field extraction
# ---------------------------------------------------------------------------


def _field(value: Any, evidence: list[dict[str, Any]], confidence: str = "high") -> dict[str, Any]:
    return {"value": value, "evidence": evidence[:5], "confidence": confidence}


def _first_match(
    messages: list[dict[str, Any]],
    patterns: Iterable[str],
    *,
    flags: int = re.IGNORECASE,
) -> tuple[re.Match[str], dict[str, Any]] | None:
    compiled = [re.compile(pattern, flags) for pattern in patterns]
    for message in messages:
        raw = answer_text(message.get("text") or "") or normalize_text(message.get("text") or "")
        for pattern in compiled:
            match = pattern.search(raw)
            if match:
                return match, message
    return None


def _all_text(messages: list[dict[str, Any]]) -> str:
    return "\n".join(answer_text(message.get("text") or "") or normalize_text(message.get("text") or "") for message in messages)


def extract_fields(messages: list[dict[str, Any]], skus: list[str]) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    fields: dict[str, Any] = {}
    evidence: dict[str, list[dict[str, Any]]] = {}

    def set_field(key: str, value: Any, message: dict[str, Any] | None, confidence: str = "high") -> None:
        if value is None or value == "":
            return
        fields[key] = value
        if message is not None:
            evidence[key] = [message_evidence(message)]

    # Supplier answers take precedence over employee questions.  A question
    # such as "是否支持 FedEx？" must not become a confirmed shipping method.
    supplier_messages = [
        message for message in messages
        if str((message.get("sender") or {}).get("role") or "") == "supplier"
    ]
    search_messages = supplier_messages + [message for message in messages if message not in supplier_messages]

    # Supplier Chinese name.  Prefer an answer adjacent to a "中文名称/全称"
    # question, and never mistake our own company name for the supplier.
    own_company_markers = ("示例企业",)
    candidate_names: list[tuple[int, str, dict[str, Any]]] = []
    for index, message in enumerate(messages):
        raw = normalize_text(message.get("text") or "")
        if not raw:
            continue
        names = re.findall(r"([\u4e00-\u9fff]{2,}(?:有限公司|有限责任公司|股份有限公司))", raw)
        for name in names:
            if any(marker in name for marker in own_company_markers):
                continue
            score = 0
            if re.search(r"中文名称|中文全称|供应商全称|完整的中文名称|全称", raw):
                score += 5
            if index > 0:
                previous = normalize_text(messages[index - 1].get("text") or "")
                if re.search(r"中文名称|中文全称|供应商全称|全称", previous):
                    score += 6
            if any(sku.lower() in raw.lower() for sku in skus):
                score += 1
            candidate_names.append((score, name, message))
    if candidate_names:
        candidate_names.sort(key=lambda item: (-item[0], item[1]))
        best_score, best_name, best_message = candidate_names[0]
        set_field("supplier_name", best_name, best_message, confidence="high" if best_score >= 5 else "medium")

    # Weights.
    match = _first_match(search_messages, [
        r"(?:产品重量|产品净重|净重)\s*[：:]?\s*(?:是|为|有)?\s*([\d.]+\s*(?:kg|千克|公斤|g|克)?)",
    ])
    if match:
        parsed = parse_weight(match[0].group(1))
        set_field("net_weight", format_weight(parsed) if parsed else match[0].group(1), match[1])
    match = _first_match(search_messages, [
        r"(?:包装重量|毛重|外箱重量)\s*[：:]?\s*(?:是|为|有)?\s*([\d.]+\s*(?:kg|千克|公斤|g|克)?)",
    ])
    if match:
        parsed = parse_weight(match[0].group(1))
        set_field("gross_weight", format_weight(parsed) if parsed else match[0].group(1), match[1])

    # Dimensions.
    match = _first_match(search_messages, [
        # 最后一段必须贪婪：用 [0-9.]+? 会让 "520x173x555" 只吃到 "520x173x5"，
        # 因为惰性量词会尽量少匹配、把剩下的数字留给可选单位去失败。
        # 前缀允许只写「尺寸」：供应商口语基本都说「尺寸 200x150x100mm」。
        # 但「尺寸」前不能是「包装/外箱」，否则「包装尺寸」会被当成产品尺寸抢走，
        # 还把值截断（实测「包装尺寸 是 500x180x520mm」被提成 product=500x180x5）。
        r"(?:产品尺寸|产品长宽高|产品规格|(?<!包装)(?<!外箱)尺寸)\s*[：:]?\s*(?:是|为|有)?\s*([0-9.]+?\s*[*x×X]\s*[0-9.]+?\s*[*x×X]\s*[0-9.]+(?:\s*(?:mm|cm|m|inch|in|英寸))?)",
    ])
    if match:
        set_field("product_dimensions", match[0].group(1), match[1])
    match = _first_match(search_messages, [
        r"(?:包装尺寸|外箱尺寸|包装长宽高)\s*[：:]?\s*(?:是|为|有)?\s*([0-9.]+?\s*[*x×X]\s*[0-9.]+?\s*[*x×X]\s*[0-9.]+(?:\s*(?:mm|cm|m|inch|in|英寸))?)",
    ])
    if match:
        set_field("package_dimensions", match[0].group(1), match[1])

    # Stock.
    # 供应商的说法很口语：「库存只有 30 台了」「库存还剩 200」「库存还有 58 件」。
    # 只认「库存：30」会把带副词的整句漏掉，导致明明报了数却判成未取得。
    match = _first_match(search_messages, [
        # 前后都允许残留标点与口语副词：按 SKU 切片后可能变成
        # 「库存： ， ， 只有 35 台」，副词跑到标点后面去了。
        r"(?:库存|可售库存|现货)\s*(?:数量)?\s*[：:]?[\s，,、。:：]*"
        r"(?:只有|仅剩|仅|还剩|还有|剩余|剩|为|是|有)?[\s，,、。:：]*(\d[\d,]*)",
        # 按仓库报库存是最常见的形式：「美东仓 1200 台，美西 800」。
        # 抓第一个仓的数字作为可核对库存，明细另行记录。
        r"(?:美东|美中|美西|美南|美北)\s*(?:仓)?\s*[：:]?\s*(\d[\d,]*)",
    ])
    if match:
        reported = int(match[0].group(1).replace(",", ""))
        statement = str(match[1].get("text") or "")
        # A question or one empty warehouse is not evidence of zero inventory.
        warehouse = r"(?:美东|美中|美西|美南|美北)\s*仓?"
        warehouse_zero = (re.match(warehouse, match[0].group(0)) or
                          re.search(warehouse + r"\s*$", match[0].string[:match[0].start()]))
        questionable_zero = reported == 0 and (warehouse_zero or re.search(r"[?？]|是否|是不是", statement))
        if not questionable_zero:
            set_field("stock", reported, match[1])
    elif re.search(r"库存\s*(?:已)?更新|库存.*补货", _all_text(messages)):
        fields["stock"] = None
        fields["stock_note"] = "供应商已回复库存有更新/会补货，但未给出可核对的数值"

    # Replenishment.  Only a supplier statement counts; an employee question
    # such as "补货计划吗？" is not an answer.
    supplier_statements = [
        message for message in supplier_messages
        if "？" not in (answer_text(message.get("text") or "") or normalize_text(message.get("text") or ""))
        and "吗" not in (answer_text(message.get("text") or "") or normalize_text(message.get("text") or ""))
    ]
    match = _first_match(supplier_statements, [
        # 供应商最常见的说法是「补货计划：10 件，11月15日到货」，
        # 只认「会补货/有补货」会漏掉「补货计划」这种写法，数量就丢了。
        r"(?:补货计划|补货数量|计划补货|补货|会补货|有补货|到货时间|预计到货)[^\n。；;]{0,80}",
    ])
    if match:
        set_field("replenishment_plan", match[0].group(0), match[1])
    elif re.search(r"补货|到货", _all_text(supplier_messages)):
        fields["replenishment_plan"] = "供应商提到补货/到货，但未给出数量和日期"

    # Prices.
    price_patterns = [
        (r"(?:DDP|自提DDP|自提价)\s*[：:]?\s*(?:USD|US\$|\$|€|EUR|RMB|¥)?\s*([\d,]+(?:\.\d+)?)", "pickup_ddp_price"),
        (r"(?:一件代发|代发价|代发价格)\s*[：:]?\s*(?:USD|US\$|\$|€|EUR|RMB|¥)?\s*([\d,]+(?:\.\d+)?)", "dropship_price"),
    ]
    for pattern, key in price_patterns:
        match = _first_match(search_messages, [pattern])
        if match:
            set_field(key, money(match[0].group(1)), match[1])
    match = _first_match(search_messages, [
        r"(?:产品单价|单价|产品价格)\s*[：:]?\s*(?:USD|US\$|\$|€|EUR|RMB|¥)?\s*([\d,]+(?:\.\d+)?)",
    ])
    if match:
        set_field("unit_price", money(match[0].group(1)), match[1])
    match = _first_match(search_messages, [
        r"(?:物流费|运费|头程|尾程)\s*[：:]?\s*(?:USD|US\$|\$|€|EUR|RMB|¥)?\s*([\d,]+(?:\.\d+)?)",
    ])
    if match:
        set_field("freight", money(match[0].group(1)), match[1])
    if re.search(r"Prepaid\s*Label", _all_text(messages), re.IGNORECASE):
        fields["prepaid_label"] = True

    # Product link.
    for message in search_messages:
        raw = answer_text(message.get("text") or "") or normalize_text(message.get("text") or "")
        for link in URL_RE.findall(raw):
            if any(domain in link for domain in ("kdocs.cn", "work.weixin.qq.com", "weixin.qq.com", "wps.cn")):
                continue
            set_field("product_link", link.rstrip(".,;，。；"), message)
            break
        if fields.get("product_link"):
            break

    # Packaging language.
    match = _first_match(search_messages, [
        r"([^\n。；;]{0,20}(?:不含中文|全英文包装|英文包装|无中文|中文包装|包装含中文)[^\n。；;]{0,30})",
    ])
    if match:
        packaging_value = re.split(r"滤芯|NSF|https?://", match[0].group(1))[0].strip(" ，,。；;")
        set_field("packaging_language", packaging_value, match[1])

    # Colors: only explicit supplier-confirmed color statements, not SKU
    # suffixes.  The latter are kept as a hint but still require confirmation.
    color_messages = []
    for message in supplier_messages:
        raw = answer_text(message.get("text") or "") or normalize_text(message.get("text") or "")
        if re.search(r"(?:颜色|色号|可供颜色)", raw) and any(word in raw.lower() for word in COLOR_WORDS):
            color_messages.append(message)
    if color_messages:
        colors = []
        joined = "\n".join(answer_text(message.get("text") or "") or normalize_text(message.get("text") or "") for message in color_messages)
        for word in COLOR_WORDS:
            if word.lower() in joined.lower():
                colors.append(word)
        fields["product_color"] = list(dict.fromkeys(colors))
        evidence["product_color"] = [message_evidence(message) for message in color_messages[:5]]
    else:
        hints = []
        for sku in skus:
            lower = sku.lower()
            for word in ("black", "white", "grey", "gray", "silver", "gold", "blue", "red", "green", "brown", "beige"):
                if word in lower and word not in hints:
                    hints.append(word)
        if hints:
            fields["product_color_hint"] = hints

    # Payment account: attachment or explicit text.
    payment_messages = []
    payment_files = []
    for message in messages:
        raw = answer_text(message.get("text") or "") or normalize_text(message.get("text") or "")
        sender_role = str((message.get("sender") or {}).get("role") or "")
        is_question = bool(re.search(r"[？?]\s*$", raw)) or bool(re.search(r"麻烦提供|请提供|麻烦也?提供|需要提供|是否", raw))
        # 收款账号不一定由供应商在群里给：更常见是开发/数据私聊拿到后转述。
        # 因此「内部人的私聊 + 明确提到收款账号 + 带一长串数字」也算已取得。
        is_internal_private = (
            not str(message.get("roomid") or "")
            and sender_role in {"employee", "developer", "data", "operations", "colleague"}
            # 账号常写成 6222 0000 1111 2222，先去掉空格再判断长度
            and bool(re.search(r"\d{8,}", re.sub(r"[\s\-]", "", raw)))
        )
        if (
            (sender_role == "supplier" or is_internal_private)
            and re.search(r"收款账号|收款账户|银行账号|付这里|付款账号", raw)
            and not is_question
        ):
            payment_messages.append(message)
        for media in message.get("media") or []:
            name = str(media.get("file_name") or Path(str(media.get("file_path") or "")).name)
            if any(keyword in name.lower() for keyword in BANK_KEYWORDS):
                payment_files.append({"file_name": name, "file_path": media.get("file_path"), "message": message_evidence(message)})
    if payment_files or payment_messages:
        fields["payment_account"] = {
            "files": payment_files,
            "messages": [message_evidence(message) for message in payment_messages],
        }
        evidence["payment_account"] = [message_evidence(message) for message in payment_messages[:3]]

    # Cooperation status.
    # 开发在群里的原话常是「这家合作流程已经走完，能正常收款发货」——
    # 原来那一串词一个都匹配不上（只有「能正常发货」，文本是「能正常收款发货」），
    # 于是「合作/收款/发货状态待确认」一直不消失（2026-11-06 演练实测）。
    match = _first_match(search_messages, [
        r"(没问题|可以收款|可以正常发货|能正常发货|确认收款|合作已确认|可以合作|合作没问题)",
        r"(?:合作流程|合作)(?:已经|已)?(?:走完|谈妥|确认|敲定|完成|没问题)",
        r"(?:能|可以)(?:正常)?收款(?:和|、|及)?发货",
        r"(?:能|可以)(?:正常)?发货(?:和|、|及)?收款",
    ])
    if match:
        set_field("cooperation", match[0].group(0), match[1], confidence="medium")

    # Shipping method.
    match = _first_match(search_messages, [r"([^\n。；;]{0,30}(?:自提|一件代发|FedEx|UPS|卡派|零担|仓库有人|打单)[^\n。；;]{0,60})"])
    if match:
        set_field("shipping_method", match[0].group(1).strip(), match[1])

    # Certification: attachment names and keywords.
    cert_names = []
    manual_names = []
    for message in messages:
        for media in message.get("media") or []:
            name = str(media.get("file_name") or Path(str(media.get("file_path") or "")).name)
            if any(keyword.lower() in name.lower() for keyword in CERT_KEYWORDS):
                cert_names.append(name)
            if any(keyword.lower() in name.lower() for keyword in MANUAL_KEYWORDS):
                manual_names.append(name)
        if str((message.get("sender") or {}).get("role") or "") != "supplier":
            continue
        raw = answer_text(message.get("text") or "") or normalize_text(message.get("text") or "")
        for keyword in ("NSF", "UL", "ETL", "CE", "ROHS", "FCC"):
            if keyword.lower() in raw.lower() and keyword not in cert_names:
                cert_names.append(keyword)
    if cert_names:
        fields["certifications"] = list(dict.fromkeys(cert_names))
    if manual_names:
        fields["manual_path"] = list(dict.fromkeys(manual_names))

    # Category / region / platform hints from the batch notes and text.
    joined = _all_text(messages)
    if re.search(r"欧洲|EU|德国|法国|意大利|西班牙|波兰|葡萄牙|罗马尼亚", joined, re.IGNORECASE):
        fields.setdefault("region", "EU")
    if re.search(r"美国|US|USA|Doba", joined, re.IGNORECASE):
        fields.setdefault("region", "US")
    for platform in ("Doba", "ArkSwift", "大建", "Giga"):
        if platform.lower() in joined.lower():
            fields.setdefault("platform", platform)
            break

    return fields, evidence


# ---------------------------------------------------------------------------
# Excel / media inspection
# ---------------------------------------------------------------------------


HEADER_SYNONYMS = {
    "sku": ("sku", "产品型号", "型号", "编码", "货号", "item", "model", "产品编码"),
    "product_name": ("产品名称", "品名", "名称", "product name"),
    "category": ("类目", "分类", "category"),
    # 尺寸类：只认完整的「产品尺寸」「包装尺寸」列。
    # 参数表常同时有「产品长/宽/高」的拆分列，它们和完整尺寸列冗余，
    # 若也映射进来会互相覆盖，反而丢掉「520x173x555」这种完整值。
    "product_dimensions": ("产品尺寸", "产品长宽高", "尺寸", "product size"),
    "package_dimensions": ("包装尺寸", "外箱尺寸", "包装长宽高", "package size"),
    "net_weight": ("净重", "产品重量", "产品净重", "net weight"),
    "gross_weight": ("毛重", "包装重量", "gross weight"),
    "stock": ("库存", "可售库存", "库存数量", "stock", "qty"),
    "pickup_ddp_price": ("ddp", "自提价", "自提ddp", "pickup"),
    "dropship_price": ("一件代发", "一件代发价", "代发价", "dropship"),
    "product_color": ("颜色", "产品颜色", "color"),
    "product_link": ("产品链接", "链接", "url", "product link"),
    # 注意：不能用笼统的「包装」，否则「包装长/宽/高」会被误吞到这里。
    "packaging_language": ("包装语言", "packaging language"),
    "certifications": ("认证", "certification", "certificate"),
}


def _normalize_header(value: object) -> str:
    raw = str(value or "").strip().lower()
    return re.sub(r"[\s_\-（）()【】\[\]:：/]+", "", raw)


def parse_excel_file(path: str | Path) -> dict[str, Any]:
    target = Path(path)
    result: dict[str, Any] = {"file": str(path), "file_name": target.name, "sheets": [], "rows": [], "error": None}
    if not target.exists():
        result["error"] = "文件不存在"
        return result
    if target.suffix.lower() not in {".xlsx", ".xlsm"}:
        result["error"] = f"暂不支持 {target.suffix}，请另存为 xlsx"
        return result
    try:
        import openpyxl  # type: ignore
    except Exception:
        result["error"] = "未安装 openpyxl"
        return result
    try:
        workbook = openpyxl.load_workbook(target, data_only=True, read_only=True)
    except Exception as exc:
        result["error"] = f"无法打开：{type(exc).__name__}"
        return result
    synonym_map = []
    for key, names in HEADER_SYNONYMS.items():
        for name in names:
            synonym_map.append((_normalize_header(name), key))
    synonym_map.sort(key=lambda item: len(item[0]), reverse=True)
    for sheet in workbook.worksheets:
        rows = list(sheet.iter_rows(min_row=1, max_row=min(sheet.max_row or 0, 200), values_only=True))
        # 先尝试「横向表」：第一行是字段名，下面每行一个 SKU。
        header_row = None
        column_map: dict[int, str] = {}
        best_score = 0
        for index, row in enumerate(rows[:25]):
            current: dict[int, str] = {}
            for column, value in enumerate(row):
                if value is None:
                    continue
                normalized = _normalize_header(value)
                for synonym, key in synonym_map:
                    if synonym and (normalized == synonym or synonym in normalized):
                        current.setdefault(column, key)
                        break
            if len(current) > best_score:
                best_score = len(current)
                header_row = index
                column_map = current

        # 供应商的参数表常是「转置表」：第一列是字段名（产品尺寸、净重…），
        # 第一行是各个 SKU。横表识别不到时，转成横表再识别一次。
        # 之前这里漏掉，导致参数表解析出 0 行，尺寸重量全部丢失。
        if header_row is None or best_score < 2:
            transposed = _transpose_rows(rows)
            for index, row in enumerate(transposed[:25]):
                current: dict[int, str] = {}
                for column, value in enumerate(row):
                    if value is None:
                        continue
                    normalized = _normalize_header(value)
                    for synonym, key in synonym_map:
                        if synonym and (normalized == synonym or synonym in normalized):
                            current.setdefault(column, key)
                            break
                if len(current) > best_score:
                    best_score = len(current)
                    header_row = index
                    column_map = current
            if best_score >= 2:
                rows = transposed
                # 转置表第一行第一个单元格常是「类目名」（如「风扇」），
                # 它其实是 SKU 列的列头，只是不叫「SKU」。把它补进 column_map。
                if rows and header_row is not None and 0 not in column_map:
                    column_map[0] = "sku"
                result.setdefault("_note", []).append(f"{sheet.title} 识别为转置表，已转置解析")

        if header_row is None or best_score < 2:
            result["sheets"].append({"sheet": sheet.title, "header_row": None, "mapped_columns": 0, "row_count": 0})
            continue
        extracted = []
        for row in rows[header_row + 1:]:
            item = {}
            for column, key in column_map.items():
                if column < len(row) and row[column] not in (None, ""):
                    item[key] = row[column]
            sku = str(item.get("sku") or "").strip()
            if not sku:
                continue
            item["sku"] = sku
            item["_sheet"] = sheet.title
            item["_file"] = target.name
            extracted.append(item)
        result["sheets"].append({
            "sheet": sheet.title,
            "header_row": header_row + 1,
            "mapped_columns": best_score,
            "row_count": len(extracted),
        })
        result["rows"].extend(extracted)
    workbook.close()
    return result


def _transpose_rows(rows: list[tuple]) -> list[tuple]:
    """把「第一列字段名、第一行 SKU」的转置表转成「第一行字段名」的横表。"""
    if not rows:
        return []
    width = max(len(row) for row in rows)
    out = []
    for col in range(width):
        out.append(tuple(row[col] if col < len(row) else None for row in rows))
    return out


def inspect_media(messages: list[dict[str, Any]], sku: str = "") -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    last_context = ""
    last_conversation = None
    for message in messages:
        conversation = message.get("_conversation_id")
        if conversation != last_conversation:
            last_context = ""
            last_conversation = conversation
        current = normalize_text(message.get("text") or "")
        if current:
            last_context = current
        context_text = current or last_context
        for media in message.get("media") or []:
            path = str(media.get("file_path") or "")
            name = str(media.get("file_name") or Path(path).name)
            kind = str(media.get("media_type") or "")
            item: dict[str, Any] = {
                "file_name": name,
                "file_path": path,
                "media_type": kind,
                "byte_size": media.get("byte_size"),
                "sender": (message.get("sender") or {}).get("name") or "",
                "sender_role": (message.get("sender") or {}).get("role") or "unknown",
                "time": message.get("time"),
                "msgid": message.get("source_msgid"),
                "category": "other",
                "context_text": context_text[:800],
                "checks": [],
            }
            lower = name.lower()
            if kind == "image" or Path(path).suffix.lower() in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
                item["category"] = "image"
                item.update(inspect_image(path))
            elif lower.endswith(".pdf"):
                if any(keyword.lower() in lower for keyword in MANUAL_KEYWORDS):
                    item["category"] = "manual"
                elif any(keyword.lower() in lower for keyword in CERT_KEYWORDS):
                    item["category"] = "certification"
                elif any(keyword.lower() in lower for keyword in BANK_KEYWORDS):
                    item["category"] = "payment"
                else:
                    item["category"] = "pdf_other"
                item.update(inspect_pdf(path, sku=sku))
            elif lower.endswith((".xlsx", ".xlsm", ".xls")):
                item["category"] = "excel"
                item["checks"] = [{
                    "rule": "excel_present", "label": "Excel 附件", "status": "pass",
                    "severity": "block", "detail": name,
                }]
            else:
                item["checks"] = [{
                    "rule": "file_present", "label": "附件", "status": "pass",
                    "severity": "review", "detail": f"{name}（{kind or '未知类型'}）",
                }]
            findings.append(item)
    return findings


def check_url(url: str, timeout: float = 3.0) -> bool | None:
    """Return True if reachable, False for a clear 4xx/5xx, None if unverifiable.

    ``None`` is important: a corporate proxy, DNS failure or timeout must not
    be reported as "the supplier gave an invalid link".

    The default timeout is deliberately short.  A link check is a nice-to-have
    signal, and a slow supplier host must not stall the whole 13-step run.
    """
    if not url:
        return None
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return 200 <= int(response.status) < 400
    except urllib.error.HTTPError as exc:
        return False if 400 <= int(exc.code) < 500 else None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Change detection
# ---------------------------------------------------------------------------


def detect_changes(messages: list[dict[str, Any]], directory: dict[str, Any]) -> list[dict[str, Any]]:
    current_user = str((directory.get("current_user") or {}).get("name") or "")
    supplier_codes = set(directory["by_code"])
    changes: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for message in messages:
        raw = answer_text(message.get("text") or "") or normalize_text(message.get("text") or "")
        if not raw or not any(keyword in raw for keyword in CHANGE_KEYWORDS):
            continue
        # A batch assignment note saying "库存暂未回复，后续更新" is a pending
        # data request, not a change event.
        if re.search(r"分销.*新增.*SKU", raw) and re.search(r"未回复|暂未回复|后续回复|待回复", raw):
            continue
        # A question such as "库存是否有变动呢？" is a request for data, not a
        # change event.  Only explicit statements may become changes.
        if re.search(r"[？?]\s*$", raw) and not re.search(r"已更新|调整为|涨价|降价|变为|改成|更新为", raw):
            continue
        if re.search(r"是否|请问|麻烦提供|麻烦确认|需要最新|是否有", raw) and not re.search(r"已更新|调整为|请注意|更新了|改成|变为", raw):
            continue
        if len(raw) < 8:
            continue
        # Only consider messages that mention a known supplier code or a SKU.
        codes = [code for code in supplier_codes if re.search(rf"\b{re.escape(code)}\b", raw, re.IGNORECASE)]
        skus = extract_skus(raw)
        if not codes and not skus:
            continue
        field = "产品信息"
        if re.search(r"价格|DDP|涨价|降价|调价|费用", raw, re.IGNORECASE):
            field = "价格"
        elif re.search(r"库存|补货|到货|断货|缺货|上架", raw, re.IGNORECASE):
            field = "库存/补货"
        elif re.search(r"材质|外壳|颜色|尺寸|重量", raw, re.IGNORECASE):
            field = "产品信息"
        elif re.search(r"物流|运费|快递|FedEx|UPS", raw, re.IGNORECASE):
            field = "物流"
        new_value: Any = None
        if field == "产品信息":
            match = re.search(r"(?:材质|外壳)[是为]?\s*([^\s，,。；;]{1,20})", raw)
            if match:
                new_value = match.group(1)
        elif field == "价格":
            numbers = re.findall(r"[\d]+(?:\.\d+)?", raw)
            new_value = numbers[:4] or None
        elif field == "库存/补货":
            match = re.search(r"库存\s*[：:]?\s*(\d[\d,]*)", raw)
            new_value = match.group(1) if match else "有更新，具体数值待确认"
        sender = (message.get("sender") or {})
        sender_name = str(sender.get("name") or "")
        sender_role = str(sender.get("role") or "unknown")
        notified = bool(sender_role == "employee" and re.search(r"请注意|已更新|更新|调整", raw))
        key = (skus[0] if skus else (codes[0] if codes else ""), field, raw[:80])
        if key in seen:
            continue
        seen.add(key)
        changes.append({
            "change_id": f"CHG-{len(changes)+1:03d}",
            "supplier_code": codes[0] if codes else "",
            "sku": skus[0] if skus else "",
            "skus": skus,
            "field": field,
            "old_value": None,
            "new_value": new_value,
            "summary": raw[:300],
            "source": "wecom_message",
            "sender": sender_name,
            "sender_role": sender_role,
            "detected_at": message.get("time"),
            "already_notified": notified,
            "notification_roomid": message.get("roomid") or "",
            "notification_group": message.get("_display_name") or "",
            "evidence": [message_evidence(message)],
            "status": "pending_confirmation" if sender_role != "employee" else "observed_in_notification_group",
        })
    return changes

def extract_batch_declarations(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从消息里提取「供应商：X 批次编号：Y」声明，产出批次档案行。

    与 detect_batch_assignments 的区别：那边只服务于 13 步任务生成（要有资料缺口才出待办），
    这里只做「批次登记」——群里声明过的批次就算，用于批次下拉自动出现
    （2026-11-11 用户要求：拉 01 进新群后 @01 发「供应商：IBHL 批次编号：IBHL20000127」，
    系统要自动把 群/缩写/批次 三样对上）。
    """
    out: dict[str, dict[str, Any]] = {}
    for message in messages:
        raw = normalize_text(message.get("text") or "")
        if not raw or _is_example_text(raw):
            continue
        # 一条消息里 ≥2 个批次编号 = 批量指派，不能据此把批次绑到当前群
        if len(set(BATCH_TOKEN_RE.findall(raw.upper()))) >= 2:
            continue
        # recent_messages 返回的字段是 room / time（不是 roomid / msgtime）
        roomid = str(message.get("roomid") or message.get("room") or "").strip()
        try:
            msgtime = int(message.get("msgtime") or 0)
        except (TypeError, ValueError):
            msgtime = 0
        if not msgtime:
            stamp = str(message.get("time") or "").strip()
            if stamp:
                try:
                    import datetime as _dt

                    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m-%d %H:%M", "%H:%M"):
                        try:
                            parsed = _dt.datetime.strptime(stamp, fmt)
                            if fmt in ("%m-%d %H:%M", "%H:%M"):
                                parsed = parsed.replace(year=_dt.datetime.now().year)
                            msgtime = int(parsed.timestamp() * 1000)
                            break
                        except ValueError:
                            continue
                except Exception:
                    msgtime = 0
        for pattern in (SUPPLIER_BATCH_RE, ASSIGN_RE_ALT):
            for match in pattern.finditer(raw):
                groups = match.groupdict()
                batch = str(groups.get("batch") or "").strip().upper()
                raw_supplier = str(groups.get("supplier") or groups.get("code") or "").strip()
                # 供应商缩写只认开头的 2-10 位大写字母/数字；「GVFY（欧洲）批次」「示例供应商d8c3」这类
                # 带中文的写法只取真实缩写部分，取不到就留空，绝不能让中文占缩写字段。
                code_match = re.match(r"[A-Za-z0-9]{2,10}", raw_supplier)
                supplier = code_match.group(0).upper() if code_match else ""
                if not batch:
                    continue
                # 模板示例（XXX20261102）不是真实批次
                if supplier in ("XXX", "XX", "TEST") or batch.startswith(("XXX", "TEST")):
                    continue
                item = out.get(batch)
                if item is None:
                    out[batch] = {
                        "batch_id": batch,
                        "supplier_code": supplier,
                        "roomid": roomid,
                        "msgtime": msgtime,
                        "text": raw[:200],
                    }
                else:
                    if not item.get("supplier_code") and supplier:
                        item["supplier_code"] = supplier
                    if msgtime > int(item.get("msgtime") or 0):
                        item["msgtime"] = msgtime
                        item["roomid"] = roomid or item.get("roomid") or ""
    return list(out.values())

SKU_HEADER_KEYS = ("产品sku", "sku", "型号", "产品型号", "模型", "item", "mpn", "partnumber")


def skus_from_group_excel(db_path, roomid: str, media_root, limit: int = 8) -> list[str]:
    """从群内最近的 xlsx 附件里读 SKU 列，兜底补全批次 SKU 清单。

    供应商常只发「发货情况.xlsx」而不是正文里点型号，SKU 就在「产品SKU」列里
    （2026-11-12 WKBZ 实测：P68MK45 / C682M778K 都在这个 Excel）。
    """
    import glob as _glob
    import re as _re
    import sqlite3 as _sq
    from pathlib import Path as _Path

    rid = str(roomid or "").strip()
    if not rid:
        return []
    try:
        conn = _sq.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = _sq.Row
        rows = conn.execute(
            "SELECT msgid FROM messages WHERE roomid = ? AND raw_json LIKE ? ORDER BY msgtime DESC LIMIT ?",
            (rid, "%.xlsx%", limit * 4),
        ).fetchall()
        conn.close()
    except Exception:
        return []
    # 媒体可能落在两个目录：settings.media_dir（data/media）和老的 agent_home/media，
    # 两个都找一遍，避免路径变了就取不到。
    roots = [_Path(str(media_root))]
    try:
        roots.append(_Path(str(media_root)).parent.parent / "media")
    except Exception:
        pass
    out: list[str] = []
    seen: set[str] = set()
    for row in rows:
        mid = str(row["msgid"] or "")
        if not mid:
            continue
        candidates: list[str] = []
        for root in roots:
            candidates.extend(_glob.glob(str(root / f"*{mid}*xlsx")))
        for path in candidates:
            parsed = parse_excel_file(path)
            for rec in parsed.get("rows") or []:
                value = str(rec.get("sku") or "").strip()
                if not value or value.upper() in seen:
                    continue
                # 过滤批次号本身和明显不是型号的短串
                if _re.fullmatch(r"[A-Z]{2,8}\d{6,8}", value.upper()):
                    continue
                if len(value) < 4:
                    continue
                seen.add(value.upper())
                out.append(value)
            if out:
                return out
    return out
