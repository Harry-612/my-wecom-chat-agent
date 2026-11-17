"""追问话术模板：把待办缺口转成可以直接发给供应商的中文问句。

为什么用模板而不是让模型现场生成：
1. 发给供应商的话要稳定、不跑偏，模板可控；
2. 不依赖模型可用性，模型挂了也能出草稿；
3. 同一类缺口每次措辞一致，供应商看着不突兀。

用法：
    line = draft_for("收款账号待核对", detail, skus)
    summary = summary_draft([{title, detail, skus}, ...])
"""

from __future__ import annotations

import re
from typing import Any

# 按待办标题匹配追问话术。键是标题里的关键片段，命中即用。
TEMPLATES: list[tuple[str, str]] = [
    (
        "中文全称",
        "麻烦提供一下贵司营业执照上的完整中文名称，我们用于合同签署和系统建档。",
    ),
    (
        # 只说要什么，不列字段。开户行、户名、账号、币种这些供应商给账号时自然会带上，
        # 列出来反而像在盘问，而且币种多数情况下从收款方式就看得出。
        "收款账号",
        "麻烦提供有效的收款账户。",
    ),
    (
        # 发货周期我们从来没要求问供应商，去掉。
        # 收款方式一般在给账号时会说明，没说明才需要问。
        "合作/收款",
        "请提供商品包装、图片和库存信息，我们将据此核对资料。。"
        "请一并补充缺少的商品资料。",
    ),
    (
        # 只有欧洲才涉及单独税费，也只有欧洲才需要确认具体国家。
        # 走哪个平台、物流费都不用在这里问。
        # 键用「国家」而不是「国家/区域」：实际待办标题是
        # 「发往欧洲哪个国家待确认」，用带斜杠的键匹配不上会掉到兜底话术
        # 「麻烦补充一下「发往欧洲哪个国家」相关的信息」（2026-11-06 实测）。
        "国家",
        "如果这批货是发往欧洲，麻烦说明具体国家——欧盟各国税费不同，需要单独核算。",
    ),
    (
        # 只缺包装重量（毛重）时，不要连产品净重一起再问一遍
        "净重/毛重",
        "麻烦补一下包装重量（含包装的总重），单位 LB 或 KG 都行。",
    ),
    (
        "毛重",
        "麻烦补一下包装重量（含包装的总重），单位 LB 或 KG 都行。",
    ),
    (
        # 产品尺寸已经有了，只缺包装尺寸
        "包装尺寸",
        "产品尺寸已收到，麻烦再补一下包装尺寸（长×宽×高），inch 或 cm 都行。",
    ),
    (
        "重量",
        "麻烦提供产品净重和包装重量（含包装总重），单位 LB 或 KG 都可以。",
    ),
    (
        "尺寸",
        "麻烦提供产品尺寸和包装尺寸（长×宽×高），inch 或 cm 都可以。",
    ),
    (
        # 「库存/补货待供应商补充」有两种情况，不能共用一句「提供库存数量」：
        #   1. 完全没给库存 → 问库存数量
        #   2. 库存给了但低于 50 → 该问「补多少、几号到货」，不是再问库存
        # 这里只保留「完全没给库存」的话术；「库存低」的场景在 draft_for
        # 里根据 detail 单独生成，避免把已给的库存又问一遍。
        "库存/补货",
        "麻烦提供当前库存数量，以及补货周期（几天能补到）。",
    ),
    (
        "库存低",
        "库存已收到，但数量偏低，麻烦确认补货计划：补多少、大概几号能到货。",
    ),
    (
        "价格变动",
        "看到价格有调整，麻烦确认一下最新报价是否已包含全部费用（含运费、包装）。",
    ),
    (
        "产品链接",
        "麻烦提供这些 SKU 的产品链接（官网或平台链接），我们做资料比对。",
    ),
    (
        "说明书",
        "麻烦提供产品英文说明书，PDF 或 Word 都行。",
    ),
    (
        "认证",
        "麻烦提供产品认证资料（UL/ETL 认证或质检报告）。",
    ),
    (
        "图片",
        "麻烦提供产品实拍图和包装图，白底最佳。",
    ),
    (
        # ⑧ 供应商文件里的参数/图片对不上时，问清以哪个为准。
        # 不问清楚就填表，六个表之间会互相打架，返工成本比问一句高得多。
        "以哪个为准",
        "核对时发现几处数据对不上，麻烦确认以哪个为准，我们按您确认的版本填表。",
    ),
    (
        "参数不一致",
        "您提供的文件里参数有相互矛盾的地方，麻烦确认以哪个为准（具体项目见下方）。",
    ),
    (
        "图片不一致",
        "图片和参数表里的细节对不上（颜色/尺寸标注/配件），麻烦确认以哪个为准。",
    ),
]

# 兜底：没命中模板时，用待办标题拼一句通用的。
FALLBACK = "麻烦补充一下「{title}」相关的信息，谢谢。"

# 这些待办是我方内部动作，不能变成问供应商的话。
# 比如「网盘权限未开通」是我们自己的权限问题，「通知草稿待发送」是内部待办，
# 写成「麻烦补充网盘权限相关信息」发给供应商会莫名其妙。
INTERNAL_ONLY: tuple[str, ...] = (
    "网盘权限",
    "待发送",
    "通知草稿",
    "价格变更提醒",
    "供应商追问",
    # 用「人工核对」而不是「待人工核对」：供应商给了收款账号后，引擎生成的是
    # 「收款账号需人工核对」（内部核对动作），只匹配「待人工核对」会漏掉，
    # 结果又把「麻烦提供有效的收款账户」问一遍（2026-11-06 演练实测复现）。
    "人工核对",
    # ⑥ 供应商不提供资料时，这句是给开发说的，不是给供应商说的。
    "开发联系",
    "升级开发",
    "需开发介入",
)


def developer_escalation_draft(item_desc: str = "") -> str:
    """⑥ 运营要的资料供应商不给时，生成一段给开发的话。

    为什么要开发出面：运营和数据组都只是对接人，真正压得动供应商的是
    当初谈合作的开发。直接在群里@供应商催，多数时候只会又一次石沉大海。
    """
    tail = f"（具体：{item_desc}）" if item_desc else ""
    return (
        "这几项资料供应商一直没给，麻烦你帮忙联系一下推进" + tail + "。"
        "催到了我们马上接着整理。"
    )

# 填六表时缺的参数 → 追问里该怎么说。
# 六表的填法参照别人已填好的行：尺寸、重量、颜色、图片这些必须由供应商给，
# 拿不到就不该硬填，要回头去群里要。
OTA_MISSING_MAP: list[tuple[str, str]] = [
    ("未取到产品尺寸", "产品尺寸（长×宽×高）"),
    ("未取到包装尺寸", "包装尺寸（长×宽×高）"),
    ("未取到产品净重", "产品净重"),
    ("未取到包装重量", "包装重量"),
    ("未取到颜色", "产品颜色"),
    ("未取到图片", "产品图片"),
    ("未取到材质", "产品材质"),
]


def draft_for_ota(detail: str, skus: Any = None) -> str:
    """「填写金山在线六表」缺参数时，生成去群里要资料的追问。

    detail 里形如：
        ● 5548CJ
          供应商SKU: 5548CJ
          ⚠ 未取到产品尺寸、未取到包装尺寸、未取到产品净重
    """
    body = str(detail or "")
    missing: list[str] = []
    for key, label in OTA_MISSING_MAP:
        if key in body and label not in missing:
            missing.append(label)
    if not missing:
        return ""
    sku_list = _clean_skus(skus)
    if not sku_list:
        # sku 字段常为空，SKU 写在 detail 的「● 5548CJ」行里
        sku_list = [m for m in re.findall(r"●\s*([A-Za-z0-9][A-Za-z0-9\-]{2,20})", body)][:5]
    who = f"（{'、'.join(sku_list[:5])}）" if sku_list else ""
    return (
        f"麻烦提供以下产品参数{who}：{'、'.join(missing)}。"
        "尺寸单位 inch 或 cm 都可以，重量 LB 或 KG 都可以；"
        "有现成的参数表直接发文件也行。"
    )


def _clean_skus(skus: Any) -> list[str]:
    if not skus:
        return []
    if isinstance(skus, str):
        skus = [s for s in re.split(r"[,，、\s]+", skus) if s]
    return [str(s).strip() for s in skus if str(s).strip()][:8]


def draft_for(title: str, detail: str = "", skus: Any = None, role: str = "") -> str:
    """把一条待办转成一句可以直接发群里的追问。内部动作返回空串。"""
    text = str(title or "")

    # 内部动作不问供应商
    if any(key in text for key in INTERNAL_ONLY):
        return ""
    # 派给运营的待办是「要不要整理」，不是发给供应商的话，
    # 生成出来会导致数据组把内部决策问题发给供应商。
    if str(role or "").lower() in {"operations", "ops"}:
        return ""

    # 填表类（金山六表 / 通用版表模版）：2026-11-05 起系统不再参与。
    # 流程改为「开发找供应商按模版填好，再交给数据组」，
    # 所以这里既不生成追问草稿，也不提示数据组去催。
    if "金山" in text or "六表" in text or "填表" in text or "通用版表" in text:
        return ""

    body = ""
    # 库存低是特例：detail 里带着「库存 X，低于 Y」的语义，比 title 更准。
    # 优先看 detail，避免把已给的库存又问一遍「提供库存数量」。
    detail_low = str(detail or "")
    if "库存" in text and re.search(r"库存\s*\d+|低于\s*\d+|偏低", detail_low):
        for key, template in TEMPLATES:
            if key == "库存低":
                body = template
                break
    if not body:
        for key, template in TEMPLATES:
            if key in text:
                body = template
                break
    if not body:
        body = FALLBACK.format(title=text.replace("待确认", "").replace("待核对", "").replace("待补充", ""))

    sku_list = _clean_skus(skus)
    if sku_list and not re.search(r"SKU|这批|这些", body):
        body = f"{body}（涉及：{'、'.join(sku_list[:5])}）"
    return body


def summary_draft(items: list[dict[str, Any]], supplier_name: str = "") -> str:
    """把一批待办合成一段可以一次发出去的汇总追问。

    做两层去重：
    1. 完全相同的话术只说一次；
    2. 同一话题（尺寸/重量/库存/价格）只说一次——「填写金山六表」的追问
       往往和「尺寸待确认」「重量待确认」重复，汇总里问两遍同样的事很别扭。
    """
    lines: list[str] = []
    seen: set[str] = set()
    seen_topics: set[str] = set()

    def topics_of(text: str) -> set[str]:
        found: set[str] = set()
        if "尺寸" in text:
            found.add("尺寸")
        if "重量" in text or "净重" in text:
            found.add("重量")
        if "库存" in text:
            found.add("库存")
        if "报价" in text or "价格" in text:
            found.add("价格")
        return found

    for item in items or []:
        line = draft_for(
            str(item.get("title") or ""),
            str(item.get("detail") or ""),
            item.get("skus") or item.get("sku"),
        )
        if not line or line in seen:
            continue
        seen.add(line)
        topics = topics_of(line)
        # 话题单一时做覆盖判断；话题复合（如六表同时要尺寸+重量）也照此判定
        if topics and topics <= seen_topics:
            continue
        seen_topics |= topics
        lines.append(line)
    if not lines:
        return ""
    head = f"{supplier_name}，麻烦协助确认以下信息：" if supplier_name else "麻烦协助确认以下信息："
    numbered = "\n".join(f"{i}. {line}" for i, line in enumerate(lines, 1))
    return f"{head}\n{numbered}\n\n请按以上项目逐条回复，谢谢。"
