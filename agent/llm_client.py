"""一次性的模型问答（给反馈窗口用）。

内部仍走 ProxyClient，只是把「取客户端 + 发一次请求 + 取正文」包成一个函数，
调用方不用关心云端代理的细节。
"""

from __future__ import annotations

from typing import Any, Mapping


def chat_once(settings: Any, messages: list[Mapping[str, Any]], *, max_tokens: int = 1500) -> str:
    from .llm_proxy import ProxyClient

    client = ProxyClient.from_settings(settings)
    if client is None:
        raise RuntimeError("未配置云端模型代理")
    # 模型代理偶尔返回 200 但正文为空（链路降级到推理模型时思考吃掉全部 token）。
    # 空正文不算成功，最多重试 3 次；全空才把空串交回去。
    last = ""
    for attempt in range(3):
        result = client.chat(messages, max_tokens=max_tokens)
        choices = result.get("choices") or []
        if not choices:
            last = ""
            continue
        message = choices[0].get("message") or {}
        content = str(message.get("content") or "").strip()
        if content:
            return content
        last = ""
    return last
