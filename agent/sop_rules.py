from __future__ import annotations

"""Deterministic SOP rules.

Everything in this module is a pure function: the same input always produces
the same output.  The rules are deliberately conservative.  When a value is
missing or cannot be proven from evidence the function returns ``review`` or
``missing`` instead of guessing.  The orchestrator turns those states into a
human confirmation gate.

信息提取铁律（写死，不得绕过）
-------------------------------
所有产品字段（尺寸、重量、颜色、库存、价格、国家、认证等）必须从
**私聊 + 群聊的全部消息与全部文件**里提取，缺一不可：

1. 文字消息：正则提取（extract_fields 已做）。
2. Excel/表格：必须解析，且要支持「横表」和「转置表」两种格式。
   —— 转置表 = 第一列是字段名、第一行是 SKU（供应商参数表常见）。
   —— 多个版本的参数表并存时，取字段最全的那一行，不能取到只有 SKU 的旧版。
3. 图片/PDF/压缩包：图片要做内容识别（白底/场景/尺寸），PDF 要抽文本。

判定「字段缺失」之前，必须先确认上述所有来源都已解析过。任何「聊天记录
里没有」的结论，都必须建立在「消息 + 文件全部解析完」之后，否则就是漏提，
不是真的缺。
"""

import hashlib
import math
import os
import re
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable

SHANGHAI = timezone(timedelta(hours=8))
CN_RE = re.compile(r"[\u4e00-\u9fff]")

# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------


def text(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def to_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        cleaned = str(value).replace(",", "").replace("，", "")
        cleaned = re.sub(r"[^0-9.\-]", "", cleaned)
        if not cleaned or cleaned in {"-", ".", "-."}:
            return None
        try:
            number = float(cleaned)
        except ValueError:
            return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def money(value: object) -> float | None:
    number = to_float(value)
    if number is None:
        return None
    return float(Decimal(str(number)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def sha256_file(path: str | Path, chunk: int = 1024 * 1024) -> str | None:
    target = Path(path)
    if not target.exists() or not target.is_file():
        return None
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def parse_dimensions(value: object) -> tuple[float, float, float, str] | None:
    """Parse ``60*40*30cm`` / ``60×40×30 cm`` into (L, W, H, unit)."""
    if value is None:
        return None
    raw = str(value).replace("×", "*").replace("x", "*").replace("X", "*")
    match = re.search(
        r"(\d+(?:\.\d+)?)\s*\*\s*(\d+(?:\.\d+)?)\s*\*\s*(\d+(?:\.\d+)?)\s*(mm|cm|m|inch|in|英寸)?",
        raw,
        re.IGNORECASE,
    )
    if not match:
        return None
    unit = (match.group(4) or "cm").lower()
    if unit == "in":
        unit = "inch"
    return (float(match.group(1)), float(match.group(2)), float(match.group(3)), unit)


# 整理资料注意事项 26.10.26：尺寸单位统一用 in、重量统一用 LB，
# 供应商给 cm / g 的要自己换算。内部比较仍按 cm/kg（历史数据都是这个口径），
# 输出给人和汇报时用下面两个函数换成 in / LB。
CM_PER_INCH = 2.54
G_PER_LB = 453.59237


def cm_to_inch(value: float) -> float:
    return float(value) / CM_PER_INCH


def kg_to_lb(value: float) -> float:
    return float(value) * 1000.0 / G_PER_LB


def format_dimensions_inch(dim: tuple[float, float, float, str] | None) -> str:
    """把尺寸换成「长×宽×高 in」给人看；解析不了返回空串。"""
    cm = dimensions_to_cm(dim)
    if not cm:
        return ""
    l, w, h = (cm_to_inch(v) for v in cm)
    return f"{l:.1f}×{w:.1f}×{h:.1f} in"


def format_weight_lb(value_kg: float | None) -> str:
    if not value_kg:
        return ""
    return f"{kg_to_lb(value_kg):.2f} LB"


def dimensions_to_cm(value: tuple[float, float, float, str] | None) -> tuple[float, float, float] | None:
    if not value:
        return None
    a, b, c, unit = value
    factor = {"mm": 0.1, "cm": 1.0, "m": 100.0, "inch": 2.54}.get(unit)
    if not factor:
        return None
    return (round(a * factor, 2), round(b * factor, 2), round(c * factor, 2))


def format_dimensions(value: tuple[float, float, float, str] | None) -> str:
    if not value:
        return ""
    a, b, c, unit = value
    return f"{a:g}*{b:g}*{c:g}{unit}"


def parse_weight(value: object, default_unit: str = "kg") -> tuple[float, str] | None:
    if value is None:
        return None
    raw = str(value).lower()
    match = re.search(r"(\d+(?:\.\d+)?)\s*(kg|千克|公斤|g|克|lb|磅)?", raw)
    if not match:
        return None
    number = float(match.group(1))
    unit = (match.group(2) or default_unit).lower()
    if unit in {"g", "克"}:
        return (round(number / 1000.0, 4), "kg")
    if unit in {"lb", "磅"}:
        return (round(number * 0.45359237, 4), "kg")
    return (round(number, 4), "kg")


def format_weight(value: tuple[float, str] | None) -> str:
    if not value:
        return ""
    return f"{value[0]:g}{value[1]}"


def today_iso() -> str:
    return datetime.now(SHANGHAI).isoformat()


# ---------------------------------------------------------------------------
# Basic checks
# ---------------------------------------------------------------------------


def check_sku(sku: str) -> dict[str, Any]:
    has_cn = bool(CN_RE.search(sku or ""))
    return {
        "rule": "sku_no_chinese",
        "label": "SKU 不含中文",
        "status": "fail" if has_cn else "pass",
        "severity": "block",
        "detail": f"SKU={sku!r} 含中文，必须建立英文/数字编码映射" if has_cn else f"SKU={sku!r} 不含中文",
    }


def parse_replenish_qty(plan: str) -> float | None:
    """从补货计划里解析补货数量。解析不到返回 None，调用方按「要决策」处理。"""
    if not plan:
        return None
    text = str(plan)
    # 优先匹配「补货 200」「数量 200」「200 件」这类明确说法
    for pattern in (
        # 「在途 2000」是供应商最常用的说法，必须认
        r"在途\s*[:：]?\s*(\d+(?:\.\d+)?)",
        r"补货(?:数量)?\s*[:：]?\s*(\d+(?:\.\d+)?)",
        r"数量\s*[:：]?\s*(\d+(?:\.\d+)?)",
        r"(\d+(?:\.\d+)?)\s*(?:件|个|pcs|PCS|台|套|箱)",
    ):
        match = re.search(pattern, text)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                continue
    return None


def has_arrival_time(plan: str) -> bool:
    """补货计划里有没有明确到货时间（日期或「X 周到货」）。"""
    if not plan:
        return False
    text = str(plan)
    patterns = (
        r"\d{1,2}\s*[月./-]\s*\d{1,2}",      # 10.23 / 10月23日
        r"\d{4}\s*[-./]\s*\d{1,2}",           # 2026-10
        r"\d+\s*(?:周|天|日)(?:后|内)",         # 3 周后
        r"(?:预计|预计到货|到货时间|ETA)",
        r"\d{1,2}\s*月\s*(?:上旬|中旬|下旬)",
    )
    return any(re.search(p, text, re.I) for p in patterns)


def check_stock(
    stock: object,
    *,
    category: str = "",
    replenishment_plan: str = "",
    stock_as_of: str | None = None,
    platform: str = "",
    warehouse: str = "",
    zero_stock_decision: str = "pending",
    now: datetime | None = None,
) -> dict[str, Any]:
    """库存与补货判定。

    2026-11-05 规则（用户明确，写死）：

    1. 群聊里供应商会给详细库存数，包括哪个仓能一件代发、哪个仓能自提。
    2. **库存 < 50** → 先向**供应商**要补货计划（数量 + 到货时间）。
    3. 只有「库存 < 50」且「供应商补货计划里的补货数量 < 50」→ 才去问**运营**
       要不要继续整理。
    4. 供应商给出库存数的时间距数据组整理时间 **> 7 天** → 数据作废，
       必须重新向供应商要最新库存。

    两步判定是关键：库存低但补货充足时，不该拿运营的时间来做无谓决策。
    """
    number = to_float(stock)
    category_text = category or ""
    plan = (replenishment_plan or "").strip()
    if number is None:
        return {
            "rule": "stock",
            "label": "库存已取得",
            "status": "missing",
            "severity": "block",
            "detail": "未取得可追溯的库存数值，必须向供应商补取",
        }

    if number == 0 and zero_stock_decision != "has_plan":
        no_plan = zero_stock_decision == "no_plan"
        return {"rule": "stock_zero", "label": "运营确认无补货计划" if no_plan else "零库存：运营确认补货计划",
                "status": "exclude" if no_plan else "review", "severity": "block", "ask_role": "operations",
                "detail": "整批停止整理。" if no_plan else "等待运营确认；确认无补货计划时整批停止整理。"}

    # ---------- 7 天时效检查（先于正库存阈值判断）----------
    # 库存是易变数据，超过 7 天的快照不能作为整理依据，先重新要数再说。
    age_days: int | None = None
    if stock_as_of:
        try:
            captured = datetime.fromisoformat(stock_as_of.replace("Z", "+00:00"))
            if captured.tzinfo is None:
                captured = captured.replace(tzinfo=SHANGHAI)
            current = now or datetime.now(SHANGHAI)
            age_days = max(0, (current - captured).days)
        except ValueError:
            age_days = None
    # 整理资料注意事项 26.10.26：超过 **3 天**才整理的资料，必须问供应商要最新库存
    # （原来写 7 天，按文档收紧到 3 天）
    if age_days is not None and age_days > 3:
        return {
            "rule": "stock_stale",
            "label": "库存数据超过 3 天",
            "status": "fail",
            "severity": "block",
            "ask_role": "supplier",
            "detail": (
                f"库存数据是 {age_days} 天前供应商提供的，超过 3 天，已失效。"
                "需重新向供应商要最新库存数（含各仓可代发/可自提数量）后再整理。"
            ),
        }

    if number == 0:
        return {"rule": "stock_zero_with_plan", "label": "运营已确认有补货计划",
                "status": "pass", "severity": "review", "detail": "运营确认后允许继续整理本批次。"}
    if number < 0:
        return {"rule": "stock_invalid", "label": "库存不能为负数", "status": "fail",
                "severity": "block", "ask_role": "supplier", "detail": "请核实库存数量。"}

    # ---------- 库存 >= 50：正常 ----------
    if number >= 50:
        return {
            "rule": "stock",
            "label": "库存充足",
            "status": "pass",
            "severity": "review",
            "detail": (
                f"库存 {number:g}"
                + (f"（{warehouse}）" if warehouse else "")
                + f"，库存数据 {age_days if age_days is not None else '未知'} 天，可直接整理"
            ),
        }

    # ---------- 库存 < 50：两步判定 ----------
    qty = parse_replenish_qty(plan)
    eta = has_arrival_time(plan)

    # 整理资料注意事项 26.10.26 特别条款：**梯子** 库存 <50 且无明确补货计划 → 直接不整理，
    # 不用问运营，只需告知运营「哪款梯子库存低于 50、无补货计划，已按规则不整理」。
    if number < 50 and any(k in category_text for k in ("梯子", "梯", "ladder")) and not (qty and qty > 50 and eta):
        return {
            "rule": "stock_ladder_exclude",
            "label": "梯子库存 < 50 且补货不明确，按规则不整理",
            "status": "exclude",
            "severity": "review",
            "ask_role": "operations_notice_only",
            "detail": (
                f"库存 {number:g}（梯子类目）。按既有约定：梯子库存低于 50 且无明确补货计划时不整理，"
                "无需征求运营意见，只需告知运营具体型号和库存情况。"
            ),
        }

    if qty is None:
        # 第一步：还没有补货计划 → 先问供应商，不要越级去问运营。
        return {
            "rule": "stock_need_supplier_plan",
            "label": "库存 < 50，需向供应商要补货计划",
            "status": "review",
            "severity": "review",
            "ask_role": "supplier",
            "detail": (
                f"库存 {number:g}"
                + (f"（{warehouse}）" if warehouse else "")
                + "，低于 50。先向供应商确认补货计划：补多少、什么时候到货。"
                "拿到数量后再定下一步。"
            ),
        }

    if qty < 50:
        # 第二步：补货也不足 50 → 这才需要运营决定要不要整理。
        return {
            "rule": "stock_need_operations",
            "label": "库存与补货都 < 50，需运营决策",
            "status": "review",
            "severity": "review",
            "ask_role": "operations",
            "detail": (
                f"库存 {number:g}"
                + (f"（{warehouse}）" if warehouse else "")
                + f"，供应商补货仅 {qty:g}（不足 50）"
                + ("，已给到货时间" if eta else "，且未给到货时间")
                + "。需要运营决定要不要现在整理。"
            ),
        }

    # 补货 >= 50：够卖，不需要打扰运营
    return {
        "rule": "stock_ok_with_plan",
        "label": "库存偏低但补货充足",
        "status": "pass",
        "severity": "review",
        "detail": (
            f"库存 {number:g}，供应商补货 {qty:g}"
            + ("，已给到货时间" if eta else "，到货时间待确认")
            + "，补货量足够，可直接整理并跟进到货。"
        ),
    }


def check_weight(net_weight: object, gross_weight: object) -> dict[str, Any]:
    net = parse_weight(net_weight)
    gross = parse_weight(gross_weight)
    if not net or not gross:
        # 和 check_dimensions 一致：分开说清缺的是净重还是毛重。
        # 统称「净重/毛重」会让已经给了净重的 SKU 也显示「要补净重」，
        # 员工会重复去问供应商已经回答过的东西。
        if net and not gross:
            label = "毛重待确认"
            detail = "净重已有，缺包装重量（毛重），必须向供应商补取"
        elif gross and not net:
            label = "净重待确认"
            detail = "毛重已有，缺产品净重，必须向供应商补取"
        else:
            label = "净重/毛重待确认"
            detail = "净重和毛重都缺失，必须向供应商补取"
        return {
            "rule": "weight_logic",
            "label": label,
            "status": "missing",
            "severity": "block",
            "detail": detail,
        }
    net_kg, gross_kg = net[0], gross[0]
    if gross_kg < net_kg:
        return {
            "rule": "weight_logic",
            "label": "毛重小于净重",
            "status": "fail",
            "severity": "block",
            "detail": (
                f"毛重 {gross_kg:g}kg 小于净重 {net_kg:g}kg，数据不合理，必须重新确认"
                f"（换算：毛重 {format_weight_lb(gross_kg)} / 净重 {format_weight_lb(net_kg)}）"
            ),
        }
    if abs(gross_kg - net_kg) < 1e-6:
        return {
            "rule": "weight_logic",
            "label": "毛重等于净重",
            "status": "review",
            "severity": "block",
            "detail": "毛重与净重完全相同，通常不合理，必须向供应商核实",
        }
    if gross_kg < net_kg * 1.02:
        return {
            "rule": "weight_logic",
            "label": "毛重与净重差距过小",
            "status": "review",
            "severity": "review",
            "detail": f"毛重 {gross_kg:g}kg 仅比净重 {net_kg:g}kg 高 {((gross_kg/net_kg-1)*100):.1f}%，建议核实包装重量",
        }
    return {
        "rule": "weight_logic",
        "label": "净重/毛重合理",
        "status": "pass",
        "severity": "block",
        "detail": f"净重 {net_kg:g}kg，毛重 {gross_kg:g}kg",
    }


def check_dimensions(product: object, package: object) -> dict[str, Any]:
    product_dim = parse_dimensions(product)
    package_dim = parse_dimensions(package)
    if not product_dim or not package_dim:
        # 分开说清楚缺哪个：产品尺寸有了却只报「尺寸待确认」，
        # 会让人以为一个字都没提到，实际缺的是包装尺寸。
        if product_dim and not package_dim:
            detail = "产品尺寸已有，缺包装尺寸（长×宽×高），必须向供应商补取"
            label = "包装尺寸待确认"
        elif package_dim and not product_dim:
            detail = "包装尺寸已有，缺产品尺寸（长×宽×高），必须向供应商补取"
            label = "产品尺寸待确认"
        else:
            detail = "产品尺寸和包装尺寸都没取到，必须向供应商补取"
            label = "尺寸待确认"
        return {
            "rule": "dimension_consistency",
            "label": label,
            "status": "missing",
            "severity": "block",
            "detail": detail,
        }
    p = dimensions_to_cm(product_dim)
    q = dimensions_to_cm(package_dim)
    if not p or not q:
        return {
            "rule": "dimension_consistency",
            "label": "尺寸单位",
            "status": "review",
            "severity": "block",
            "detail": f"尺寸单位无法识别：产品 {format_dimensions(product_dim)} / 包装 {format_dimensions(package_dim)}",
        }
    # Rotate the product box so the comparison does not depend on axis order.
    p_sorted = sorted(p)
    q_sorted = sorted(q)
    if any(qv + 0.2 < pv for pv, qv in zip(p_sorted, q_sorted)):
        return {
            "rule": "dimension_consistency",
            "label": "包装小于产品",
            "status": "fail",
            "severity": "block",
            "detail": (
                f"包装尺寸 {format_dimensions(package_dim)} 小于产品尺寸 {format_dimensions(product_dim)}，数据冲突"
                + (f"（换算：包装 {format_dimensions_inch(package_dim)} / 产品 {format_dimensions_inch(product_dim)}）"
                   if format_dimensions_inch(package_dim) and format_dimensions_inch(product_dim) else "")
            ),
        }
    if any(value > 300 or value < 1 for value in p + q):
        return {
            "rule": "dimension_consistency",
            "label": "尺寸量级异常",
            "status": "review",
            "severity": "review",
            "detail": f"尺寸量级异常：产品 {format_dimensions(product_dim)} / 包装 {format_dimensions(package_dim)}",
        }
    return {
        "rule": "dimension_consistency",
        "label": "尺寸合理",
        "status": "pass",
        "severity": "block",
        "detail": f"产品 {format_dimensions(product_dim)} / 包装 {format_dimensions(package_dim)}",
    }


def check_price(ddp: object, dropship: object) -> dict[str, Any]:
    ddp_value = money(ddp)
    dropship_value = money(dropship)
    if ddp_value is None and dropship_value is None:
        return {
            "rule": "price_presence",
            "label": "DDP/一件代发价格",
            "status": "missing",
            "severity": "block",
            "detail": "未取得 DDP 或一件代发价格，必须向供应商/平台补取",
        }
    if ddp_value is None or dropship_value is None:
        return {
            "rule": "price_presence",
            "label": "价格不完整",
            "status": "review",
            "severity": "review",
            "detail": f"DDP={ddp_value}，一件代发={dropship_value}；缺一项，需补齐",
        }
    if dropship_value < ddp_value:
        return {
            "rule": "price_relation",
            "label": "一件代发低于 DDP",
            "status": "review",
            "severity": "review",
            "detail": f"一件代发 {dropship_value:g} 低于 DDP {ddp_value:g}，通常不合理，需确认费用口径",
        }
    return {
        "rule": "price_relation",
        "label": "价格关系合理",
        "status": "pass",
        "severity": "review",
        "detail": f"DDP={ddp_value:g}，一件代发={dropship_value:g}",
    }


def check_link(link: str, reachable: bool | None = None) -> dict[str, Any]:
    if not link:
        return {
            "rule": "product_link",
            "label": "产品链接",
            "status": "missing",
            "severity": "block",
            "detail": "缺少可访问的产品链接，必须向供应商补取",
        }
    if reachable is False:
        return {
            "rule": "product_link",
            "label": "产品链接不可访问",
            "status": "fail",
            "severity": "block",
            "detail": f"链接无法访问：{link}",
        }
    if reachable is None:
        return {
            "rule": "product_link",
            "label": "产品链接",
            "status": "review",
            "severity": "block",
            "detail": f"已取得链接但尚未验证可访问性：{link}",
        }
    return {
        "rule": "product_link",
        "label": "产品链接可访问",
        "status": "pass",
        "severity": "block",
        "detail": link,
    }


def check_color(colors: Iterable[str], evidence_count: int = 0) -> dict[str, Any]:
    values = [str(value).strip() for value in colors if str(value).strip()]
    if not values:
        return {
            "rule": "product_color",
            "label": "产品颜色",
            "status": "missing",
            "severity": "review",
            "detail": "未取得供应商对每个 SKU 可供颜色的明确回复，不能仅凭 SKU/图片推断",
        }
    if evidence_count <= 0:
        return {
            "rule": "product_color",
            "label": "产品颜色",
            "status": "review",
            "severity": "review",
            "detail": f"颜色候选 {', '.join(values)} 缺少供应商原话证据",
        }
    return {
        "rule": "product_color",
        "label": "产品颜色",
        "status": "pass",
        "severity": "review",
        "detail": f"供应商确认颜色：{', '.join(values)}",
    }


def check_packaging_language(value: str) -> dict[str, Any]:
    raw = text(value)
    if not raw:
        return {
            "rule": "packaging_language",
            "label": "包装语言",
            "status": "missing",
            "severity": "review",
            "detail": "未确认包装是否含中文，必须向供应商补取",
        }
    if "不含中文" in raw or "全英文" in raw or "英文包装" in raw or "无中文" in raw:
        return {
            "rule": "packaging_language",
            "label": "包装语言",
            "status": "pass",
            "severity": "review",
            "detail": raw,
        }
    if "中文" in raw:
        return {
            "rule": "packaging_language",
            "label": "包装含中文",
            "status": "review",
            "severity": "review",
            "detail": f"包装含中文，需确认能否覆盖/更换：{raw}",
        }
    return {
        "rule": "packaging_language",
        "label": "包装语言",
        "status": "review",
        "severity": "review",
        "detail": f"包装语言描述不明确：{raw}",
    }


def check_certification(cert_names: Iterable[str], sku: str = "") -> dict[str, Any]:
    names = [str(value).strip() for value in cert_names if str(value).strip()]
    if not names:
        return {
            "rule": "certification",
            "label": "认证",
            "status": "missing",
            "severity": "review",
            "detail": "未发现认证文件或认证说明，需确认适用认证（UL/ETL/CE/NSF 等）",
        }
    matching = [name for name in names if sku and sku.lower() in name.lower()]
    if sku and not matching:
        return {
            "rule": "certification",
            "label": "认证与 SKU 对应",
            "status": "review",
            "severity": "review",
            "detail": f"发现认证文件 {', '.join(names)}，但文件名未包含当前 SKU {sku}，需人工确认适用性",
        }
    return {
        "rule": "certification",
        "label": "认证",
        "status": "pass",
        "severity": "review",
        "detail": f"认证文件：{', '.join(names)}",
    }


def check_manual(manual_names: Iterable[str], sku: str = "") -> dict[str, Any]:
    names = [str(value).strip() for value in manual_names if str(value).strip()]
    if not names:
        return {
            "rule": "manual_format",
            "label": "说明书",
            "status": "missing",
            "severity": "block",
            "detail": "未发现说明书 PDF，必须向供应商补取",
        }
    matching = [name for name in names if sku and sku.lower() in name.lower()]
    if sku and not matching:
        return {
            "rule": "manual_format",
            "label": "说明书与 SKU 对应",
            "status": "review",
            "severity": "block",
            "detail": f"发现说明书 {', '.join(names)}，但文件名未包含当前 SKU {sku}，需人工确认是否同款",
        }
    return {
        "rule": "manual_format",
        "label": "说明书",
        "status": "pass",
        "severity": "block",
        "detail": f"说明书：{', '.join(names)}",
    }


# ---------------------------------------------------------------------------
# Image / PDF inspection
# ---------------------------------------------------------------------------


def inspect_image(path: str | Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": str(path),
        "exists": Path(path).exists() if path else False,
        "width": None,
        "height": None,
        "format": None,
        "ratio": None,
        "white_background": None,
        "checks": [],
    }
    if not result["exists"]:
        result["checks"].append({
            "rule": "image_exists", "label": "图片可读取", "status": "fail",
            "severity": "block", "detail": "文件不存在或未下载",
        })
        return result
    try:
        from PIL import Image  # type: ignore
    except Exception:
        result["checks"].append({
            "rule": "image_format", "label": "图片格式", "status": "review",
            "severity": "review", "detail": "未安装 Pillow，无法读取图片尺寸；请人工核对",
        })
        return result
    try:
        with Image.open(path) as image:
            image = image.convert("RGB")
            width, height = image.size
            result.update({
                "width": width,
                "height": height,
                "format": (image.format or Path(path).suffix.lstrip(".")).upper(),
                "ratio": round(width / height, 4) if height else None,
            })
            # White-background heuristic: sample the outer border.
            pixels = image.load()
            step = max(1, min(width, height) // 200)
            border: list[tuple[int, int, int]] = []
            for x in range(0, width, step):
                border.append(pixels[x, 0])
                border.append(pixels[x, height - 1])
            for y in range(0, height, step):
                border.append(pixels[0, y])
                border.append(pixels[width - 1, y])
            if border:
                brightness = sum(sum(pixel) / 3 for pixel in border) / len(border)
                white_ratio = sum(1 for pixel in border if min(pixel) > 235) / len(border)
                result["white_background"] = bool(brightness >= 245 and white_ratio >= 0.9)
                result["border_brightness"] = round(brightness, 1)
                result["border_white_ratio"] = round(white_ratio, 3)
    except Exception as exc:
        result["checks"].append({
            "rule": "image_format", "label": "图片格式", "status": "fail",
            "severity": "review", "detail": f"图片无法读取：{type(exc).__name__}",
        })
        return result

    filename = Path(path).name
    suffix = Path(path).suffix.lower()
    width, height = result["width"], result["height"]
    ratio = result["ratio"] or 0
    checks = [
        {
            "rule": "image_format", "label": "JPG 格式",
            # 严苛执行（2026-11-13 用户要求）：非 jpg 直接判不合格
            "status": "pass" if suffix in {".jpg", ".jpeg"} else "fail",
            "severity": "block",
            "detail": f"当前格式 {suffix or '未知'}；SOP 要求 JPG，其他格式可生成副本转换",
        },
        {
            "rule": "image_pixels", "label": "像素 > 1000×1000",
            # 严苛执行：宽或高不超过 1000 直接不合格
            "status": "pass" if width > 1000 and height > 1000 else "fail",
            "severity": "block",
            "detail": f"{width}×{height}",
        },
        {
            "rule": "image_ratio", "label": "1:1 比例",
            # 1:1 严格判等，不留容差（2026-11-13 用户要求：规则就是规则）
            "status": "pass" if ratio == 1.0 else "fail",
            "severity": "block",
            "detail": f"宽高比 {ratio:.3f}",
        },
        {
            "rule": "image_filename", "label": "文件名不含中文",
            "status": "fail" if CN_RE.search(filename) else "pass",
            "severity": "block",
            "detail": filename,
        },
        {
            "rule": "image_white_background", "label": "白底图",
            "status": "pass" if result.get("white_background") else "review",
            "severity": "review",
            "detail": (
                "边框接近纯白，疑似白底图"
                if result.get("white_background")
                else f"边框亮度 {result.get('border_brightness')}，白色占比 {result.get('border_white_ratio')}；需人工确认是否白底"
            ),
        },
    ]
    result["checks"] = checks
    result["product_candidate"] = bool(
        suffix in {".jpg", ".jpeg"} and width > 1000 and height > 1000 and ratio == 1.0
    )
    return result


def inspect_pdf(path: str | Path, sku: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": str(path),
        "exists": Path(path).exists() if path else False,
        "pages": None,
        "chinese_chars": None,
        "has_chinese": None,
        "sku_in_filename": bool(sku and sku.lower() in Path(path).name.lower()) if path else False,
        "checks": [],
    }
    if not result["exists"]:
        result["checks"].append({
            "rule": "manual_format", "label": "PDF 可读取", "status": "fail",
            "severity": "block", "detail": "文件不存在或未下载",
        })
        return result
    if Path(path).suffix.lower() != ".pdf":
        result["checks"].append({
            "rule": "manual_format", "label": "PDF 格式", "status": "fail",
            "severity": "block", "detail": f"不是 PDF：{Path(path).suffix}",
        })
        return result
    try:
        from .pdf_text import sample_text
    except Exception:
        result["checks"].append({
            "rule": "manual_format", "label": "PDF 格式", "status": "pass",
            "severity": "block", "detail": "PDF 格式正确；未安装 pypdf，中文检测需人工核对",
        })
        return result
    try:
        sample = sample_text(path, max_pages=5)
        result["pages"] = sample["pages"]
        text = sample["text"]
        result["chinese_chars"] = len(CN_RE.findall(text))
        result["has_chinese"] = result["chinese_chars"] > 0
        result["text_length"] = len(text)
    except Exception as exc:
        result["checks"].append({
            "rule": "manual_format", "label": "PDF 可读取", "status": "review",
            "severity": "block", "detail": f"PDF 解析失败：{type(exc).__name__}",
        })
        return result
    checks = [
        {
            "rule": "manual_format", "label": "PDF 格式", "status": "pass",
            "severity": "block", "detail": f"{result['pages']} 页",
        },
        {
            "rule": "manual_chinese", "label": "说明书不含中文",
            "status": "fail" if result["has_chinese"] else "pass",
            "severity": "block",
            "detail": f"前 5 页检测到 {result['chinese_chars']} 个中文字符" if result["has_chinese"] else "前 5 页未检测到中文",
        },
        {
            "rule": "manual_sku", "label": "文件名包含 SKU",
            "status": "pass" if result["sku_in_filename"] else "review",
            "severity": "block",
            "detail": Path(path).name,
        },
    ]
    result["checks"] = checks
    return result


# ---------------------------------------------------------------------------
# Pricing formulas
# ---------------------------------------------------------------------------


def arkswift_price(
    unit_price: object,
    freight: object,
    *,
    fee_rate: float = 0.045,
    vat_rate: float = 0.0,
    stock: object = None,
) -> dict[str, Any]:
    """ArkSwift Europe candidate calculation.

    ``DDP = (unit price + country freight) × (1 + fee)``.  The fee is capped
    at 4.5%.  VAT is reported separately because the source data is tax
    exclusive; the final DDP still needs finance confirmation.
    """
    unit = money(unit_price)
    ship = money(freight)
    stock_value = to_float(stock)
    if unit is None or ship is None:
        return {"platform": "ArkSwift", "status": "missing", "reason": "产品单价或运费缺失"}
    fee = min(max(float(fee_rate), 0.0), 0.045)
    total = unit + ship
    ddp = total * (1 + fee)
    vat = unit * float(vat_rate)
    return {
        "platform": "ArkSwift",
        "status": "calculated",
        "unit_price": money(unit),
        "freight": money(ship),
        "fee_rate": fee,
        "vat_rate": float(vat_rate),
        "vat": money(vat),
        "ddp": money(ddp),
        "dropship": money(ddp),
        "stock": stock_value,
        "stock_zeroed": bool(stock_value is not None and stock_value < 30),
        "formula": "DDP=(产品单价+对应国家运费)*(1+手续费)",
        "note": "源数据通常不含税；DDP 最终口径需财务确认，手续费按最高 4.5%",
    }


def giga_eu_price(unit_price: object, freight: object, *, stock: object = None) -> dict[str, Any]:
    """Europe Giga (欧洲大建) DDP formula from the SOP source.

    ``total = unit + freight``
    ``ddp = total + (total + total*0.11%)*0.3% + total*0.11%``
    """
    unit = money(unit_price)
    ship = money(freight)
    stock_value = to_float(stock)
    if unit is None or ship is None:
        return {"platform": "GigaEU", "status": "missing", "reason": "产品单价或物流费缺失"}
    total = Decimal(str(unit)) + Decimal(str(ship))
    surcharge = total * Decimal("0.0011")
    ddp = total + (total + surcharge) * Decimal("0.003") + surcharge
    return {
        "platform": "GigaEU",
        "status": "calculated",
        "unit_price": money(unit),
        "freight": money(ship),
        "total": money(total),
        "ddp": money(ddp),
        "dropship": money(ddp),
        "stock": stock_value,
        "stock_zeroed": bool(stock_value is not None and stock_value < 30),
        "formula": "DDP=总费用+(总费用+总费用*0.11%)*0.3%+总费用*0.11%",
        "note": "折扣价/专享价和偏远运费需业务确认",
    }


def doba_price(
    pickup_price: object,
    dropship_price: object,
    *,
    stock: object = None,
    prepaid_label: bool | None = None,
) -> dict[str, Any]:
    pickup = money(pickup_price)
    dropship = money(dropship_price)
    stock_value = to_float(stock)
    zeroed = bool(stock_value is not None and stock_value < 10)
    return {
        "platform": "Doba",
        "status": "calculated" if pickup is not None or dropship is not None else "missing",
        "pickup": 0 if zeroed else pickup,
        "dropship": 0 if zeroed else dropship,
        "stock": stock_value,
        "stock_zeroed": zeroed,
        "prepaid_label": prepaid_label,
        "pickup_allowed": bool(prepaid_label) if prepaid_label is not None else None,
        "formula": "Doba 一件代发/自提价格为固定价；库存 < 10 调 0；自提必须有 Prepaid Label",
        "note": "手续费仍待业务补充；无 Prepaid Label 不得标记可自提",
    }


def shipping_limit_level(text: str) -> str:
    """判定自提/代发的物流指定情况（整理资料注意事项 26.10.26）。

    返回：
        "both"   UPS 和 FedEx 都能指定        → 不需要备注
        "one"    只能指定其中一个            → 通知运营 + 奥塔表备注
        "none"   两个都不能指定              → 询问运营是否需要整理
        ""       没提到                     → 不判断

    只在文本里出现明确表述时才返回结果，避免把「支持 UPS/FedEx」误判成限制。
    """
    s = str(text or "")
    if not s:
        return ""
    low = s.lower()
    both_kw = ("都能指定", "都可以指定", "均可指定", "都支持指定", "两个都可以")
    none_kw = ("都不能指定", "都不可以指定", "都不支持", "两个都不能", "均不能指定")
    one_kw = ("只能发ups", "只发ups", "仅ups", "只能ups",
              "只能发fedex", "只发fedex", "仅fedex", "只能fedex",
              "只能指定ups", "只能指定fedex")
    if any(k in s or k in low for k in none_kw):
        return "none"
    if any(k in s or k in low for k in both_kw):
        return "both"
    if any(k in s or k in low for k in one_kw):
        return "one"
    return ""


def check_multi_parcel(text: str) -> dict[str, Any]:
    """多包裹且货值高（整理资料注意事项 26.10.26 特别提示）。

    触发：文本里明确提到「多包裹 / 多个包裹 / 分包裹」且「货值高 / 价值高 / 高货值」。
    命中后提示：这类产品要额外注意（分批到货、清点、保险），不强制拦截。
    """
    s = str(text or "")
    if not s:
        return {"rule": "multi_parcel", "label": "多包裹货值", "status": "pass",
                "severity": "review", "detail": ""}
    multi = any(k in s for k in ("多包裹", "多个包裹", "分包裹", "分成几个包裹", "多件发出"))
    high = any(k in s for k in ("货值高", "价值高", "高货值", "金额高"))
    if multi and high:
        return {
            "rule": "multi_parcel",
            "label": "多包裹且货值高",
            "status": "review",
            "severity": "review",
            "detail": "供应商提到该产品会分多个包裹发出且货值较高：注意分批到货清点、运输保险和签收核对。",
        }
    return {"rule": "multi_parcel", "label": "多包裹货值", "status": "pass",
            "severity": "review", "detail": ""}
