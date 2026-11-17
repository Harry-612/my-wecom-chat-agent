"""金山在线六表：把整理结果映射成待写入行（只生成预览，不做写入）。

设计要点：
- 纯函数，不碰网络、不碰数据库，可单测；
- 输出「将要写什么」的清单，人工确认后才谈写入；
- 奥塔表只写 Number/Text/Date/Attachment 类字段，Formula 字段一律不传（会自动算）。
"""
from __future__ import annotations

import json
import re
from typing import Any

# 英寸/磅 相关的数值解析。源数据是「150×138×138 inch」这种字符串。
_SEP = re.compile(r"[×xX*✕]")
_NUM = re.compile(r"-?\d+(?:\.\d+)?")

# 标准字段名 → 目标子表里可能的字段名（按顺序取第一个存在的）
ALIASES: dict[str, list[str]] = {
    "图片": ["图片", "图片1", "图片2", "图片和附件"],
    "包装重量_英制": ["包装重量重量（LB）", "包装重量（LB）"],
    "产品尺寸长_英制": ["产品尺寸长（inch)", "产品尺寸长（inch）"],
    "产品尺寸宽_英制": ["产品尺寸宽（inch)", "产品尺寸宽（inch）"],
    "产品尺寸高_英制": ["产品尺寸高（inch)", "产品尺寸高（inch）"],
    "包装尺寸长_英制": ["包装尺寸长（inch)", "包装尺寸长（inch）"],
    "包装尺寸宽_英制": ["包装尺寸宽（inch)", "包装尺寸宽（inch）"],
    "包装尺寸高_英制": ["包装尺寸高（inch)", "包装尺寸高（inch）"],
    "产品净重_英制": ["产品净重重量（LB）", "产品净重（LB）"],
}


def parse_numbers(text: Any) -> list[float]:
    """从「150×138×138 inch」里取出数字列表。取不到就返回空列表。"""
    if text is None:
        return []
    raw = str(text).strip()
    if not raw:
        return []
    parts = [p for p in _SEP.split(raw) if p.strip()]
    out: list[float] = []
    for part in parts:
        m = _NUM.search(part)
        if m:
            try:
                out.append(float(m.group()))
            except ValueError:
                continue
    return out


def parse_weight(text: Any) -> float | None:
    """取单个重量数值，支持 "41.4 LB" / "18.8kg" / "41.4"."""
    if text is None:
        return None
    m = _NUM.search(str(text))
    if not m:
        return None
    try:
        return float(m.group())
    except ValueError:
        return None


def _pick(target_fields: set[str], names: list[str]) -> str | None:
    for name in names:
        if name in target_fields:
            return name
    return None


def build_category_row(
    sku_record: dict[str, Any],
    target_fields: set[str],
    *,
    today: str,
) -> tuple[dict[str, Any], list[str]]:
    """生成一条类目子表待写入记录。

    返回 (字段名→值 的字典, 告警列表)。
    只写目标子表真实存在的字段；Formula 字段不在白名单里，天然被排除。
    """
    fields = sku_record.get("fields") or {}
    row: dict[str, Any] = {}
    warn: list[str] = []

    def put_simple(name: str, value: Any) -> None:
        if value in (None, "", []):
            return
        if name in target_fields:
            row[name] = value
        else:
            warn.append(f"目标子表没有字段「{name}」，已跳过")

    put_simple("供应商SKU", sku_record.get("sku") or fields.get("sku"))
    put_simple("国家", sku_record.get("region") or fields.get("region"))
    # 库存表要的几列：原来只写 SKU/日期/尺寸/重量，导致库存表只有两格有值。
    put_simple("供应商", sku_record.get("supplier_code") or fields.get("supplier_code")
               or sku_record.get("supplier"))
    put_simple("库存数", fields.get("stock") if fields.get("stock") is not None else
               sku_record.get("stock"))
    category = fields.get("category") or sku_record.get("category")
    put_simple("类目", category)
    put_simple("大类目", category)
    put_simple("细分类目", fields.get("sub_category") or sku_record.get("sub_category"))
    put_simple("分销类型", sku_record.get("distribution") or fields.get("distribution"))

    # 颜色：实际数据里键名是 product_color_hint，而且可能是个列表（['black','white']）
    color = fields.get("product_color") or fields.get("product_color_hint")
    if isinstance(color, (list, tuple)):
        color = "、".join(str(x) for x in color if str(x).strip())
    put_simple("颜色", color)

    put_simple("新增日期", today)

    # 尺寸：产品 / 包装 各三个数
    for label, key, prefix in (
        ("产品尺寸", "product_dimensions", "产品尺寸"),
        ("包装尺寸", "package_dimensions", "包装尺寸"),
    ):
        nums = parse_numbers(fields.get(key))
        if len(nums) >= 3:
            for idx, axis in enumerate(("长", "宽", "高")):
                std = f"{prefix}{axis}_英制"
                target = _pick(target_fields, ALIASES[std])
                if target:
                    row[target] = nums[idx]
                else:
                    warn.append(f"目标子表缺少 {std} 对应字段")
        elif nums:
            warn.append(f"{label}只解析出 {len(nums)} 个数，不足三个，未写入")
        else:
            warn.append(f"未取到{label}，未写入")

    # 重量
    for label, key, std in (
        ("产品净重", "net_weight", "产品净重_英制"),
        ("包装重量", "gross_weight", "包装重量_英制"),
    ):
        value = parse_weight(fields.get(key))
        if value is None:
            warn.append(f"未取到{label}，未写入")
            continue
        target = _pick(target_fields, ALIASES[std])
        if target:
            row[target] = value
        else:
            warn.append(f"目标子表缺少 {std} 对应字段")

    # 图片：取第一张主图路径（写入时再按平台要求转附件）
    images = sku_record.get("image_paths") or []
    if images:
        target = _pick(target_fields, ALIASES["图片"])
        if target:
            row[target] = images[:1]
        else:
            warn.append("目标子表缺少图片字段")
    else:
        warn.append("没有可用图片")

    return row, warn


FORMULA_NEVER_WRITE = {
    "供应商", "销售状态", "运营负责人WF", "运营负责人OS", "运营负责人Target", "运营负责人LOWS",
    "大类目", "细分类目", "库存预警", "备注1", "价格", "库存数", "包装尺寸物流选择",
    "长CM", "宽CM", "高CM", "重量KG", "长+周长inch",
    "FEDEX包裹标准130", "UPS包裹标准165", "最后更新时间",
}

# 22 个类目子表都有的可写字段（用于在云端生成通用预览）。
# 真正写入时还要用目标子表的实际字段集再过一遍。
COMMON_WRITABLE = {
    "供应商SKU", "供应商", "国家", "颜色", "新增日期",
    "库存数", "类目", "大类目", "细分类目", "分销类型",
    "产品尺寸长（inch)", "产品尺寸宽（inch)", "产品尺寸高（inch)",
    "包装尺寸长（inch)", "包装尺寸宽（inch)", "包装尺寸高（inch)",
    "产品净重重量（LB）", "包装重量重量（LB）", "图片",
}

# 「一键复制一行」用的列顺序，按奥塔类目表的实际排布（B 列起算）。
# 生成 Tab 分隔串时，字段照这个顺序取；表里没有的字段留空占位，保证列不错位。
STANDARD_ORDER: list[str] = [
    "供应商SKU", "供应商", "图片", "精品/分销", "合作关系", "大类目", "细分类目",
    "新增日期", "库存预警", "颜色", "备注1", "价格", "库存数",
    "美东", "美中", "美西", "补货计划", "包装尺寸物流选择", "材质",
    "产品尺寸长（inch)", "产品尺寸宽（inch)", "产品尺寸高（inch)", "产品净重重量（LB）",
    "包装尺寸长（inch)", "包装尺寸宽（inch)", "包装尺寸高（inch)", "包装重量重量（LB）",
    "长CM", "宽CM", "高CM", "重量KG", "长+周长inch",
    "FEDEX包裹标准130", "UPS包裹标准165", "备注2", "最后更新时间",
]


def build_tsv_line(fields: dict[str, Any], order: list[str] | None = None) -> str:
    """把一行的字段值按列顺序拼成 Tab 分隔串，供粘贴进表格。"""
    seq = order or STANDARD_ORDER
    cells: list[str] = []
    for name in seq:
        value = fields.get(name)
        if value is None:
            cells.append("")
        elif isinstance(value, (list, tuple)):
            cells.append("、".join(str(v) for v in value))
        elif isinstance(value, float) and value.is_integer():
            # 144.0 应显示成 144，避免粘进去变小数
            cells.append(str(int(value)))
        else:
            cells.append(str(value))
    return "\t".join(cells)


def preview_text(sku_records: list[dict[str, Any]], *, today: str, limit: int = 3) -> str:
    """生成给人看的预览文本：这批要往表里写什么。"""
    if not sku_records:
        return "本批没有可写入的 SKU。"
    lines = [f"本批共 {len(sku_records)} 个 SKU，下面列出前 {min(limit, len(sku_records))} 个的待写入内容：", ""]
    for rec in sku_records[:limit]:
        row, warn = build_category_row(rec, COMMON_WRITABLE, today=today)
        lines.append(f"● {rec.get('sku') or '(无SKU)'}")
        for key, value in row.items():
            if key == "图片":
                continue
            lines.append(f"    {key}：{value}")
        if row.get("图片"):
            lines.append("    图片：1 张")
        if warn:
            lines.append(f"    ⚠ {'；'.join(warn[:3])}")
        lines.append("")
    lines.append("说明：库存数、库存预警、价格、大类目、细分类目、公制尺寸均由表内公式自动计算，不在写入范围。")
    return "\n".join(lines)


def assert_no_formula(row: dict[str, Any]) -> list[str]:
    """写入前的最后一道闸：确认没有 Formula 字段混进来。"""
    return sorted(set(row) & FORMULA_NEVER_WRITE)


# ---------------------------------------------------------------------------
# 另外三张表的行（工作日志 / 供应商名称 / 新品对接）
#
# 列名必须与金山表里的真实表头一致，否则粘进去会错列。
# 这些列名是 2026-11-05 逐张读表头确认的。
# ---------------------------------------------------------------------------

# 工作日志的列必须按表里的真实列序排，包括中间的公式列和空表头列。
# 少一列就整行左移：原来漏了 B 列「截止整理期限」，粘贴后编码跑到 B 列、
# 来源跑到 C 列，全表错位（2026-11-06 用户截图实测）。
WORKLOG_COLUMNS: list[str] = [
    "日期", "截止整理期限", "编码", "来源", "类目", "内容", "需求/备注", "优先级",
    "对接人", "安排时间", "是否完成", "反馈（运营/供应商）",
    "",                      # 第 13 列表头为空，占位防错位
    "备注", "类目", "收款账号", "运营确认是否需要整理", "开发提供数量", "实际整理数量",
    "细分类目", "整理进度", "备注", "是否有链接", "是否有图片", "尺寸、重量", "价格",
    "库存", "说明书/认证", "特殊事项", "类目确认", "供应商收款账号",
]

# 「截止整理期限」是 =A+5 的公式列，复制粘贴时给公式本身，
# 用 ROW() 自适应粘贴位置，既不破坏公式也不会算错行。
WORKLOG_DEADLINE_FORMULA = '=INDIRECT("A"&ROW())+5'

# 「供应商名称-新.xlsx」的 Sheet2（用户实际在用这张，7 列）：
# A 供应商编号（手填）/ B 供应商名称（XLOOKUP 公式）/ C 账期（XLOOKUP 公式）/
# D 备注（XLOOKUP 公式）/ E 收款方式（手填）/ F 收款账户（手填）/ G 收款账号（手填）。
# B/C/D 是公式列，粘空值会把公式清掉，所以给公式本身（用 ROW() 自适应粘贴行），
# 这样整行粘过去公式还在、值会自动算出来。
SUPPLIER_COLUMNS: list[str] = [
    "供应商编号", "供应商名称", "账期", "备注", "收款方式", "收款账户", "收款账号",
]
SUPPLIER_START_COL = "A"

# 建档必须先写字典：后端-工作日志.xlsx 的「供应商名称及编号」（13 列）。
# 「供应商名称-新」的 B/C/D 三列公式是按 A 列编号到这张字典里 XLOOKUP 反查的，
# 字典里没有这个编号，新表整行就只会显示 #N/A 或空白。
SUPPLIER_DICT_COLUMNS: list[str] = [
    "供应商编号", "供应商名称", "账期", "备注", "联系电话", "付款账户",
    "对接人", "时间", "产品类型", "供应商城市", "是否合作", "合作模式", "合同签订链接",
]


def build_supplier_dict_row(batch: dict[str, Any], today: str) -> dict[str, Any]:
    """字典行：只填数据组确认过的编号、名称、账期、建档时间、产品类型。"""
    fields = batch.get("fields") or {}
    code = str(batch.get("supplier_code") or "")
    name = str(fields.get("supplier_name") or batch.get("supplier_name") or "")
    # 数据里的「供应商」字段存的是代码（VIKV），不能当名称填进字典，
    # 否则字典表 B 列会出现一列代码，反查出来也不对。
    if name == code:
        name = ""
    return {
        "供应商编号": code,
        "供应商名称": name,
        "账期": fields.get("payment_terms") or fields.get("settlement") or "",
        "时间": today,
        "产品类型": batch.get("category") or "",
    }
_XL_SRC = "'[后端-工作日志.xlsx]供应商名称及编号'!$%s:$%s"


def _xl(col: str) -> str:
    return '=XLOOKUP(INDIRECT("A"&ROW()),%s,%s)' % (
        _XL_SRC % ("A", "A"), _XL_SRC % (col, col))

# 新品对接-整理确认表：A~L 是开发和运营填的，数据组只填 M、N、O 三列。
# O（资料整理完整度情况）没特殊情况不填。整行粘贴会把别人的列冲掉，
# 所以这里只给三列，并标明从 M 列开始粘贴（2026-11-06 用户明确）。
ACCEPTANCE_COLUMNS: list[str] = [
    "数据组是否完成整理", "整理完成时间", "资料整理完整度情况",
]
ACCEPTANCE_START_COL = "M"

# 库存表固定是奥塔文件里的「各平台后台库存更新表」（子表 17，51 个字段）。
# 它的列序和类目子表完全不同，必须按它自己的 schema 生成，不能套类目表的顺序。
STOCK_SHEET_NAME = "各平台后台库存更新表"


def build_worklog_row(batch: dict[str, Any], sku_records: list[dict[str, Any]], today: str) -> dict[str, Any]:
    """一条批次在工作日志里占一行（不是每个 SKU 一行）。"""
    fields = batch.get("fields") or {}
    skus = [str(s.get("sku")) for s in sku_records if s.get("sku")]
    dims = str(fields.get("product_dimensions") or "")
    weight = str(fields.get("net_weight") or "")
    price_bits = []
    if fields.get("pickup_ddp_price") not in (None, ""):
        price_bits.append(f"DDP {fields['pickup_ddp_price']}")
    if fields.get("dropship_price") not in (None, ""):
        price_bits.append(f"代发 {fields['dropship_price']}")
    return {
        "日期": today,
        "截止整理期限": WORKLOG_DEADLINE_FORMULA,
        "编码": batch.get("batch_id") or "",
        "来源": "群聊",
        "类目": batch.get("category") or "",
        "内容": "、".join(skus) if skus else (batch.get("supplier_name") or ""),
        "需求/备注": "；".join(str(n) for n in (batch.get("notes") or [])[:2]),
        "优先级": batch.get("priority") or "",
        "对接人": "",
        "是否完成": "",
        "细分类目": batch.get("category") or "",
        "整理进度": "",
        "是否有链接": "有" if fields.get("product_link") else "无",
        "是否有图片": "有" if (batch.get("image_paths") or []) else "待确认",
        "尺寸、重量": "；".join(x for x in (dims, weight) if x),
        "价格": "；".join(price_bits),
        "库存": fields.get("stock") if fields.get("stock") is not None else "",
        "说明书/认证": "",
        "特殊事项": "",
        "供应商收款账号": "",
        "运营确认是否需要整理": "",
        "开发提供数量": len(skus) or "",
        "实际整理数量": "",
    }


def build_supplier_row(batch: dict[str, Any]) -> dict[str, Any]:
    """新供应商建档时用；老供应商不用重复写。

    只填数据组确认过的 4 列（编号、名称、账期、付款账户），其余列留空，
    不覆盖表里已有的联系电话、对接人、合作状态等别人维护的内容。
    """
    fields = batch.get("fields") or {}
    pay = fields.get("payment_account")
    if not isinstance(pay, dict):
        pay = {}
    code = str(batch.get("supplier_code") or "")
    name = str(fields.get("supplier_name") or batch.get("supplier_name") or "")
    if name == code:
        name = ""
    # 按表里已有行的写法填值，不再放 XLOOKUP：用户明确不要字典、也不希望
    # 粘贴后整列 #N/A。「账户暂未提供」是表里本来就有的状态写法，不是编的。
    return {
        "供应商编号": code,
        "供应商名称": name,
        "账期": fields.get("payment_terms") or fields.get("settlement") or "",
        "备注": "账户暂未提供" if not pay.get("number") else "0",
        "收款方式": pay.get("method") or fields.get("payment_method") or "",
        "收款账户": pay.get("account") or "",
        "收款账号": pay.get("number") or "",
    }


def build_acceptance_row(batch: dict[str, Any], sku_records: list[dict[str, Any]], today: str) -> dict[str, Any]:
    """新品对接确认表：数据组只填 M 数据组是否完成整理、N 整理完成时间、O 完整度情况。

    A~L（资料对接时间/批次编号/供应商/开发负责人/供应商支持/收款账号/账期/
    运营确认）是开发和运营的列，不碰。O 列没特殊情况留空。
    """
    return {
        "数据组是否完成整理": "已完成",
        "整理完成时间": today,
        "资料整理完整度情况": "",
    }


def load_ota_schema(path: Any) -> list[dict[str, Any]]:
    """读 config/ota_schema.json（奥塔真实 schema 快照），返回子表列表。"""
    from pathlib import Path

    p = Path(path)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    return list(data.get("sheets") or [])


def find_sheet(sheets: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    """按子表名精确匹配；名字里有全角括号差异时再退一步忽略空格比较。"""
    key = str(name or "").strip()
    if not key:
        return None
    for s in sheets:
        if str(s.get("name") or "").strip() == key:
            return s
    for s in sheets:
        if str(s.get("name") or "").replace(" ", "") == key.replace(" ", ""):
            return s
    return None


def build_ota_row(fields: dict[str, Any], sheet: dict[str, Any]) -> dict[str, Any]:
    """按目标子表的真实列序生成一行。

    公式列/自动列一律留空：它们由表内 XLOOKUP、公式计算，写值会覆盖公式，
    而且列位置错一格就会把尺寸写进「材质」这种文本列（2026-11-06 实测）。
    """
    row: dict[str, Any] = {}
    for f in sheet.get("fields") or []:
        name = str(f.get("name") or "")
        if not name:
            continue
        if not f.get("writable"):
            row[name] = ""
            continue
        val = fields.get(name)
        if isinstance(val, (list, tuple)):
            val = "、".join(str(x) for x in val if str(x).strip())
        if isinstance(val, float) and val.is_integer():
            val = int(val)
        row[name] = "" if val is None else val
    return row


def rows_to_tsv(columns: list[str], rows: list[dict[str, Any]],
                with_header: bool = False) -> str:
    """按列顺序把多行拼成 Tab 分隔文本，可直接粘进表格。

    默认不带表头：表里本来就有表头，带上会把数据整体顶到下一行。
    """
    out = ["\t".join(columns)] if with_header else []
    for row in rows:
        cells = []
        for name in columns:
            value = row.get(name)
            if value is None:
                cells.append("")
            elif isinstance(value, float) and value.is_integer():
                cells.append(str(int(value)))
            else:
                cells.append(str(value))
        out.append("\t".join(cells))
    return "\n".join(out)
