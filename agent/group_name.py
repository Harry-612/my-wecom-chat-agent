"""从企微群名解析供应商信息。

命名惯例（用户约定）：
    苏州水源@示例企业            → 供应商名「苏州水源」
    示例企业&PMZV广东企盟         → 代码 PMZV，名称「广东企盟」
    示例企业&VDBW-苏州水源        → 代码 VDBW，名称「苏州水源」
    AI测试群                   → 无法解析，原样保留

为什么需要：群是开发建的，群名就是唯一的供应商线索（消息里没有 roomname，
批次也不一定带供应商代码）。解析不出来就退回原群名，不影响主流程。
"""

from __future__ import annotations

import re

# 常见前缀：我方公司名，出现在 & 或 @ 两侧
OWN_PREFIXES = ("示例企业", "示例业务团队")

# 形如 PMZV广东企盟 / VDBW-苏州水源 / PMZV20000120：
# 注意纯英文代码后面可能直接跟中文，\b 在中英文之间不成立，改用前瞻断言。
CODE_RE = re.compile(r"^([A-Z]{2,8})(?=[\u4e00-\u9fff]|$|\s|-|_)")


def parse_group_name(name: str) -> dict[str, str]:
    """返回 {supplier_code, supplier_name}，解析不出就给空串。"""
    raw = str(name or "").strip()
    result = {"supplier_code": "", "supplier_name": ""}
    if not raw:
        return result

    # 去掉我方前缀后的供应商片段
    def strip_own(text: str) -> str:
        out = text
        for prefix in OWN_PREFIXES:
            out = re.sub(re.escape(prefix), "", out, flags=re.IGNORECASE)
        return out.strip(" &@-_、")

    if "@" in raw:
        # 苏州水源@示例企业：@ 前是供应商
        left, right = raw.split("@", 1)
        supplier_part = left if strip_own(left) else right
        if strip_own(left):
            supplier_part = left
        else:
            supplier_part = right
        supplier_part = strip_own(supplier_part) or supplier_part.strip()
    elif "&" in raw:
        # 示例企业&PMZV广东企盟：& 后是代码 + 简称
        _, right = raw.split("&", 1)
        supplier_part = strip_own(right) or right.strip()
    else:
        supplier_part = strip_own(raw) or raw

    supplier_part = supplier_part.strip(" &@-_、")
    if not supplier_part:
        return result

    # 没有分隔符的群名（如「AI测试群」）整体当作名称，不拆代码——
    # 否则 AI 会被当成供应商代码。
    if "&" not in raw and "@" not in raw:
        result["supplier_name"] = supplier_part
        return result

    # 从片段里找代码：优先“字母+数字”的批次前缀，其次纯大写短词
    batch_prefix = re.match(r"^([A-Z]{2,8})\d{4,8}", supplier_part, re.IGNORECASE)
    if batch_prefix:
        result["supplier_code"] = batch_prefix.group(1).upper()
        result["supplier_name"] = supplier_part[batch_prefix.end():].strip(" -_、") or supplier_part
        return result

    code_match = CODE_RE.search(supplier_part)
    if code_match and len(supplier_part) > len(code_match.group(1)):
        result["supplier_code"] = code_match.group(1).upper()
        rest = (supplier_part[: code_match.start()] + supplier_part[code_match.end():]).strip(" -_、")
        result["supplier_name"] = rest or supplier_part
        return result

    result["supplier_name"] = supplier_part
    return result
