"""Which role an audit item should be raised with.

The operator works with four parties: suppliers (external), and three
internal groups -- development, operations, and other employees.  Each audit
item needs a target, otherwise the agent asks the wrong person and the
question stalls.

The mapping is deliberately explicit: step number first, then keyword
overrides.  It is data, not model output, so the same gate always lands on
the same role.
"""

from __future__ import annotations

from typing import Any

ROLE_LABELS = {
    "supplier": "供应商",
    "developer": "开发",
    "operations": "运营",
    "employee": "员工",
    "colleague": "同事",
}

# Questions that only the supplier can answer: facts about their own product.
SUPPLIER_KEYWORDS = (
    "尺寸", "重量", "库存", "补货", "价格", "报价", "自提", "一件代发",
    "图片", "说明书", "认证", "材质", "包装", "收款", "账号", "银行",
    "资料请求", "供应商",
)

# Technical / product-definition questions that development owns.
DEVELOPER_KEYWORDS = (
    "认证适用性", "技术参数", "规格书", "结构", "适配", "型号对应", "产品定义",
)

# 上线与运营侧决策。
# 注意：不含 "Ota"「六表」——那是数据组填的通用版表，不是运营的活。
# 不含「最终定价」——最终定价由数据组按表里的 DDP / 一件代发决定。
OPERATIONS_KEYWORDS = (
    "上架", "类目", "平台", "区域", "国家", "活动价", "促销",
    # 注意：不能放「补货计划」。库存规则里「先向供应商要补货计划」属于供应商的活，
    # 放这里会被误分到运营。运营只在「库存和补货都低于 50」时才介入决策。
    "供应商要求定价", "定价要求", "通知运营",
    "要不要整理", "是否需要整理", "运营决定", "运营决策", "运营确认",
)

# 数据组自己填写的字段，优先于其他角色判断（否则会被"运营"二字误分到运营）。
# 注意「Ota」「六表」「通用版表」必须在这里，归属数据组；
# 若留在 OPERATIONS_KEYWORDS 会被错误派给运营。
EMPLOYEE_KEYWORDS = (
    "运营定价参考价格", "数据组填写", "网盘归档", "归档日志",
    "Ota", "OTA", "奥塔", "六表", "通用版表", "最终定价", "填表",
    # 「供应商追问待发送」是数据组在群里发话，不是供应商自己的活；
    # 「价格/费用待财务确认」最终由数据组按 DDP/一件代发定，也不该派给供应商。
    "供应商追问", "追问待发送", "价格/费用", "待财务确认",
    # 「发往欧洲哪个国家」统一归数据组（2026-11-05）：这是数据组在群里问供应商的，
    # 不是运营的决策。运营只关心整理与否，不负责问国家。
    "发往欧洲", "哪个国家", "欧洲哪个国家",
)

# Default target by SOP step, used when no keyword matches.
STEP_DEFAULT_ROLE = {
    1: "supplier",     # 供应商身份/收款信息
    2: "employee",     # 群与 SKU 清单确认
    3: "supplier",     # 尺寸/重量
    4: "supplier",     # 库存
    5: "supplier",     # 向供应商发问
    # Ota 表（奥塔表）= 金山多维表格「奥塔伊尔蓝图项目库存运营表」，
    # 不是「六表里的两张通用版表」——那是之前的错误理解，2026-11-05 已纠正。
    # 该表按类目/国家分了 40 张子表，由数据组填写。
    6: "employee",
    # 图片/说明书/认证向供应商要，但认证适用性归开发判断，关键词会拦截。
    7: "supplier",
    # 价格分两层：上架由运营决策，最终定价由数据组按表里的 DDP / 一件代发决策。
    10: "employee",
    11: "employee",    # 网盘归档
    13: "employee",    # 日志
}


def gate_target_role(gate: dict[str, Any]) -> str:
    """Return supplier / developer / operations / employee for one gate."""
    text = f"{gate.get('title') or ''} {gate.get('detail') or ''}"
    # 员工专属项先判：像"运营定价参考价格"含"运营"字样，但归属是数据组。
    if any(keyword in text for keyword in EMPLOYEE_KEYWORDS):
        return "employee"
    for role, keywords in (
        ("developer", DEVELOPER_KEYWORDS),
        ("operations", OPERATIONS_KEYWORDS),
        ("supplier", SUPPLIER_KEYWORDS),
    ):
        if any(keyword in text for keyword in keywords):
            return role
    try:
        step = int(gate.get("step") or 0)
    except (TypeError, ValueError):
        step = 0
    return STEP_DEFAULT_ROLE.get(step, "employee")


def request_target_role(request: dict[str, Any]) -> str:
    """Requests inherit the role of the gate they came from."""
    existing = str(request.get("ask_role") or "").strip()
    if existing in ROLE_LABELS:
        return existing
    text = f"{request.get('title') or ''} {request.get('detail') or ''}"
    if any(keyword in text for keyword in EMPLOYEE_KEYWORDS):
        return "employee"
    for role, keywords in (
        ("developer", DEVELOPER_KEYWORDS),
        ("operations", OPERATIONS_KEYWORDS),
        ("supplier", SUPPLIER_KEYWORDS),
    ):
        if any(keyword in text for keyword in keywords):
            return role
    return "employee"


def role_label(role: str) -> str:
    return ROLE_LABELS.get(str(role or ""), "员工")
