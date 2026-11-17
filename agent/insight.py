"""Use the model to attach the *right* evidence to each audit item.

Rules can tell that a field is missing, but they cannot tell which messages
made that judgement -- every gap looked the same, so every audit item on a
batch ended up sharing one evidence block.  This module asks the model, once
per batch, to pick the messages that actually support each item and to state
what is missing.

The model is used for *reading and citing*, never for deciding whether to
send or write anything: outbound actions still go through human confirmation.
"""

from __future__ import annotations

import json
import re
from typing import Any

MAX_MESSAGES = 40
MAX_TEXT = 160

SYSTEM = (
    "你是企业微信供应商资料整理的审核助手。给定一个批次的聊天消息和若干条待审核事项，"
    "你要为每条事项指出：支撑它的消息编号、你根据这些消息得出的判断、以及缺什么。\n"
    "规则：\n"
    "1. 只能引用给出的消息编号，不得编造；\n"
    "2. 如果没有任何消息支撑，evidence 返回空数组，并在 judgement 里说明「会话中无相关消息」；\n"
    "3. 判断要基于消息原文，不得推测供应商没说过的内容；\n"
    "4. 只输出 JSON 数组，不要任何解释、不要 Markdown 代码块。\n"
    '每条格式：{"index": 事项编号, "evidence": [消息编号...], "judgement": "一句话判断", "missing": "缺什么，没有就空字符串"}'
)


def _message_brief(index: int, message: dict[str, Any]) -> dict[str, Any]:
    text = str(message.get("text") or "").replace("\n", " ").strip()
    return {
        "i": index,
        "t": str(message.get("time") or "").replace("T", " ")[5:16],
        "s": str(message.get("sender") or "")[:16],
        "r": {"supplier": "供应商", "company_employee": "员工"}.get(str(message.get("role") or ""), str(message.get("role") or "")),
        "x": text[:MAX_TEXT],
    }


def _extract_json(text: str) -> list[dict[str, Any]] | None:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?|```$", "", cleaned, flags=re.MULTILINE).strip()
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None


def annotate_batch(
    batch: dict[str, Any],
    gates: list[dict[str, Any]],
    client: Any,
    model: str | None = None,
    chunk_size: int = 5,
    cache: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Attach model-chosen evidence and a judgement to each gate of one batch.

    Gates are sent in small chunks: the default model is a reasoning model, so
    one call with a dozen items runs out of output tokens and returns an empty
    body (which looks exactly like "the model said nothing").

    ``gates`` must be the gates of this batch only.  Each gate gets:

    * ``evidence``    -- rewritten to the messages the model cited
    * ``ai_judgement`` -- one-line conclusion
    * ``ai_missing``   -- what is still missing
    * ``ai_model``     -- model name, for traceability
    """
    messages = batch.get("messages") or []
    if not messages or not gates:
        return gates

    # Reuse a previous answer when the batch and its gates are unchanged.
    cache_key = ""
    if cache is not None:
        from .ai_cache import batch_key

        cache_key = batch_key(batch, gates)
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            _apply_cached(gates, cached)
            return gates

    briefs = [_message_brief(index, message) for index, message in enumerate(messages[:MAX_MESSAGES], 1)]

    for start in range(0, len(gates), chunk_size):
        chunk = gates[start:start + chunk_size]
        items = [
            {
                "i": index,
                "title": str(gate.get("title") or ""),
                "detail": str(gate.get("detail") or "")[:160],
                "sku": str(gate.get("sku") or ""),
            }
            for index, gate in enumerate(chunk, 1)
        ]
        user = json.dumps({"messages": briefs, "items": items}, ensure_ascii=False)
        response = None
        # 8 concurrent calls can hit provider rate limits; one retry recovers
        # most of them without slowing the steady state.
        # 超时也重试：之前超时直接放弃，是覆盖率只有六成的主因。
        # 分块已经缩小，单次耗时下降，重试一次的代价可以接受。
        for attempt in range(3):
            try:
                response = client.chat(
                    [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
                    model=model,
                    temperature=0.1,
                    max_tokens=4000,
                )
                break
            except Exception as exc:
                if attempt < 2:
                    import time as _t

                    _t.sleep(1.2 * (attempt + 1))
                    continue
                response = None
                break
        if response is None:
            continue
        choices = response.get("choices") or []
        content = str((choices[0].get("message") or {}).get("content") or "") if choices else ""
        parsed = _extract_json(content)
        if not parsed:
            continue

        by_index: dict[int, dict[str, Any]] = {}
        for entry in parsed:
            try:
                by_index[int(entry.get("index"))] = entry
            except (TypeError, ValueError):
                continue

        for index, gate in enumerate(chunk, 1):
            entry = by_index.get(index)
            if not entry:
                continue
            cited = entry.get("evidence") or []
            picked: list[dict[str, Any]] = []
            for item in cited:
                try:
                    position = int(item)
                except (TypeError, ValueError):
                    continue
                if 1 <= position <= len(messages):
                    message = messages[position - 1]
                    picked.append({
                        "msgid": message.get("msgid"),
                        "path": message.get("path") or "$",
                        "time": message.get("time"),
                        "sender": message.get("sender"),
                        "role": message.get("role"),
                        "conversation": message.get("conversation"),
                        "text": str(message.get("text") or "")[:500],
                        "_selected_by": "model",
                    })
            if picked:
                gate["evidence"] = picked[:5]
            gate["ai_judgement"] = str(entry.get("judgement") or "").strip()[:300]
            gate["ai_missing"] = str(entry.get("missing") or "").strip()[:200]
            gate["ai_model"] = model or ""

    if cache is not None and cache_key:
        cache[cache_key] = _snapshot(gates)
    return gates


# ---------------------------------------------------------------------------
# 模板兜底：不调模型，按规则直接生成判断
# ---------------------------------------------------------------------------

# 为什么不靠模型：云端 2 核、模型链常降级到推理型，实测覆盖率在 22%~64% 之间波动，
# 交付不能用这种不稳定结果。模板能保证 100% 覆盖、秒级完成、口径统一、可追溯。
_TEMPLATES: list[tuple[tuple[str, ...], str, str]] = [
    (
        ("库存", "补货"),
        "会话里没有拿到可追溯的库存数量，因此无法判断是否触发「低于 50 需运营决策」这条规则。",
        "库存数量（不含在途）、补货计划（到货时间与数量）",
    ),
    (
        ("收款账号",),
        "供应商收款账号未确认能否有效收款，收款不通会卡住后续流程，按规则不能判为完整。",
        "有效收款账号，或开发侧确认可以正常收款",
    ),
    (
        ("合作", "发货"),
        "合作流程、能否正常发货、结算方式与账期尚未从开发侧确认，这三项是开始整理的前置条件。",
        "开发确认：合作流程已谈妥、可正常发货、结算方式与账期",
    ),
    (
        ("国家", "平台"),
        "SKU 归属平台（Doba / ArkSwift / 大建）与国家范围未明确，平台不同价格与合规要求不同。",
        "运营或开发直接给出：归属平台 + 需要整理的国家",
    ),
    (
        ("供应商中文全称",),
        "未取得供应商完整中文名称，供应商表无法建档，后续批次与归档都会对不上。",
        "供应商完整中文名称",
    ),
    (
        ("尺寸",),
        "产品尺寸或包装尺寸在 Excel、说明书、尺寸图之间存在差异，按规则三者必须完全一致。",
        "以说明书或实测为准的准确尺寸，需供应商确认",
    ),
    (
        ("重量",),
        "净重与毛重的数值关系不符合常理（相等或净重大于毛重），需要供应商重新提供准确数据。",
        "供应商确认后的净重与毛重",
    ),
    (
        ("后端日志", "对接表"),
        "进度与反馈尚未写入后端工作日志表和对接表，运营看不到这条 SKU 的整理状态。",
        "后端日志表进度记录 + 对接表反馈",
    ),
    (
        ("Ota", "OTA", "奥塔", "金山"),
        "奥塔表草稿已生成但尚未核对并写入金山在线表，未写入前这条 SKU 不算完成归档。",
        "核对后的奥塔表行，写入金山在线表",
    ),
]

_DEFAULT_WHY = "该项资料在会话中没有取得可核实的依据，按规则不能判为完整。"


def annotate_template(batch: dict[str, Any], gates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """纯规则生成判断：同样的缺失说同样的话，速度快且可复核。"""
    for gate in gates:
        # 已经有模型判断的跳过，模板只补空缺
        if gate.get("ai_judgement"):
            continue
        title = str(gate.get("title") or "")
        detail = str(gate.get("detail") or "")
        matched = False
        for keys, why, missing in _TEMPLATES:
            if any(k in title for k in keys):
                gate["ai_judgement"] = why
                gate["ai_missing"] = missing
                gate["ai_model"] = "模板规则"
                matched = True
                break
        if not matched:
            # 兜底文案带上原标题与已有说明，避免模板缺失时没有可用信息
            suffix = f"（{detail[:60]}）" if detail else ""
            gate["ai_judgement"] = _DEFAULT_WHY + suffix
            gate["ai_missing"] = title.replace("待确认", "").replace("待补充", "").replace("待核对", "")
            gate["ai_model"] = "模板规则"
    return gates


def _snapshot(gates: list[dict[str, Any]]) -> dict[str, Any]:
    """Store only what can be restored, keyed by gate id."""
    return {
        str(gate.get("gate_id")): {
            "evidence": gate.get("evidence"),
            "ai_judgement": gate.get("ai_judgement"),
            "ai_missing": gate.get("ai_missing"),
            "ai_model": gate.get("ai_model"),
        }
        for gate in gates
        if gate.get("ai_judgement")
    }


def _apply_cached(gates: list[dict[str, Any]], cached: dict[str, Any]) -> None:
    for gate in gates:
        item = cached.get(str(gate.get("gate_id")))
        if not isinstance(item, dict):
            continue
        if item.get("evidence"):
            gate["evidence"] = item["evidence"]
        gate["ai_judgement"] = item.get("ai_judgement") or ""
        gate["ai_missing"] = item.get("ai_missing") or ""
        gate["ai_model"] = item.get("ai_model") or ""
