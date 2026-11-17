"""Model client that goes through the cloud proxy.

The TokenHub key only accepts the cloud egress IP, so an employee PC cannot
call it directly.  The cloud's read-only endpoint exposes ``POST /api/llm``
which adds the credential server-side; this client speaks that endpoint.

The interface mirrors ``TokenHubClient.chat`` so ``insight`` and
``orchestrate`` can use either client without knowing which one they got.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Mapping


class ProxyModelError(RuntimeError):
    pass


class ProxyClient:
    """Call the cloud model proxy with the same signature as TokenHubClient."""

    # 120s: a long evidence-judgement reply (4000 tokens of reasoning) can take
    # 60-90s on a busy day, so 45s cut off legitimate work.  Beyond 120s the
    # request is treated as stalled.
    def __init__(self, endpoint: str, token: str = "", model: str = "", timeout: int = 150):
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.model = model
        self.timeout = timeout

    @classmethod
    def from_settings(cls, settings: Any) -> "ProxyClient | None":
        cfg = (settings.credentials.get("cloud_server") or {}) if settings else {}
        url = str(cfg.get("read_url") or os.environ.get("ARCHIVE_READ_URL") or "").rstrip("/")
        token = str(cfg.get("read_token") or os.environ.get("ARCHIVE_READ_TOKEN") or "")
        if not url:
            return None
        return cls(url + "/api/llm", token)

    def chat(
        self,
        messages: list[Mapping[str, Any]],
        *,
        model: str | None = None,
        vision: bool = False,
        **options: Any,
    ) -> dict[str, Any]:
        payload = {
            "model": model or self.model,
            "messages": [dict(item) for item in messages],
            "temperature": options.get("temperature", 0.2),
            "max_tokens": options.get("max_tokens", 1500),
        }
        if vision:
            # Ask the server to route this to the multimodal model.
            payload["vision"] = True
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        # 直连：系统代理会把到自有服务器的请求转发失败（502）。
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:300].decode("utf-8", "ignore")
            raise ProxyModelError(f"model proxy HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise ProxyModelError(f"model proxy failed: {type(exc).__name__}") from exc
