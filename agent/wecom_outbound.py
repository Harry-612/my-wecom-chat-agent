from __future__ import annotations

"""Controlled outbound adapter for WeCom supplier-group messages.

The archive SDK is read-only.  This module is deliberately separate from
``wecom.py`` so collecting messages can never call a send endpoint.  Outbound
credentials are read from environment variables and sending is disabled by
default.  A caller must also provide an explicit human confirmation and a
configured supplier/group allowlist.
"""

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any


API_ROOT = "https://qyapi.weixin.qq.com/cgi-bin"


class OutboundConfigError(RuntimeError):
    pass


class OutboundBlocked(RuntimeError):
    pass


@dataclass(frozen=True)
class GroupIdentity:
    roomid: str
    channel: str
    group_name: str
    member_ids: tuple[str, ...]
    evidence: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "roomid": self.roomid,
            "channel": self.channel,
            "group_name": self.group_name,
            "member_ids": list(self.member_ids),
            "evidence": list(self.evidence),
        }


class WeComOutboundClient:
    """Read group metadata and optionally send a customer-group text message.

    Required credential values are never accepted from a report or message
    payload.  Put the outbound application secret in the environment named by
    ``wecom_outbound.secret_env`` (default: ``WECOM_OUTBOUND_SECRET``).
    """

    def __init__(self, credentials: dict[str, Any], opener: Any | None = None):
        cfg = credentials.get("wecom_outbound") or {}
        self._cfg = cfg
        self._corpid = str(cfg.get("corpid") or (credentials.get("wecom_archive") or {}).get("corpid") or "").strip()
        secret_env = str(cfg.get("secret_env") or "WECOM_OUTBOUND_SECRET")
        self._secret = os.environ.get(secret_env, "").strip()
        # Fall back to the local-only credentials file when the env var is
        # absent.  ``credentials.local.json`` is gitignored and treated the
        # same as the archive secret, so a configured secret is acceptable.
        if not self._secret:
            self._secret = str(cfg.get("secret") or "").strip()
        self._agent_id = str(cfg.get("agent_id") or os.environ.get("WECOM_OUTBOUND_AGENT_ID", "")).strip()
        self._enabled = bool(cfg.get("enabled", False))
        self._allow_send = bool(cfg.get("allow_send", False)) and os.environ.get("WECOM_ALLOW_SEND") == "1"
        self._base_url = str(cfg.get("api_root") or API_ROOT).rstrip("/")
        self._timeout = int(cfg.get("timeout", 15))
        self._opener = opener or urllib.request.build_opener()
        self._token: tuple[str, float] | None = None
        if not self._corpid:
            raise OutboundConfigError("wecom_outbound.corpid or wecom_archive.corpid is required")

    @property
    def send_enabled(self) -> bool:
        return self._enabled and self._allow_send

    def _require_credentials(self) -> None:
        if not self._secret:
            raise OutboundConfigError("outbound secret is missing; set WECOM_OUTBOUND_SECRET or configured secret_env")

    def _request(self, method: str, path: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url = f"{self._base_url}/{path.lstrip('/')}?{urllib.parse.urlencode({'access_token': token})}"
        request = urllib.request.Request(url, data=body, method=method, headers={"Content-Type": "application/json"})
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"WeCom outbound request failed: {type(exc).__name__}") from exc
        if int(result.get("errcode", 0)) != 0:
            raise RuntimeError(f"WeCom outbound API error {result.get('errcode')}: {result.get('errmsg', 'unknown')}")
        return result

    def access_token(self) -> str:
        self._require_credentials()
        now = time.time()
        if self._token and self._token[1] > now + 60:
            return self._token[0]
        query = urllib.parse.urlencode({"corpid": self._corpid, "corpsecret": self._secret})
        request = urllib.request.Request(f"{self._base_url}/gettoken?{query}", method="GET")
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"WeCom token request failed: {type(exc).__name__}") from exc
        if int(result.get("errcode", 0)) != 0 or not result.get("access_token"):
            raise RuntimeError(f"WeCom token error {result.get('errcode')}: {result.get('errmsg', 'unknown')}")
        self._token = (str(result["access_token"]), now + int(result.get("expires_in", 7200)))
        return self._token[0]

    def inspect_group(self, roomid: str) -> GroupIdentity:
        """Resolve a room through customer-group and archive group APIs.

        Both calls are read-only.  The first successful endpoint determines
        the channel; ambiguous or unknown rooms are blocked from sending.
        """
        roomid = str(roomid or "").strip()
        if not roomid:
            raise OutboundBlocked("roomid is required")
        token = self.access_token()
        try:
            result = self._request("POST", "/externalcontact/groupchat/get", token, {"chat_id": roomid})
            group = result.get("group_chat" ) or {}
            members = group.get("member_list") or []
            return GroupIdentity(
                roomid=roomid,
                channel="external_customer_group",
                group_name=str(group.get("name") or ""),
                member_ids=tuple(str(item.get("userid") or item.get("unionid") or "") for item in members if item),
                evidence=("externalcontact/groupchat/get 返回成功",),
            )
        except RuntimeError as external_error:
            try:
                result = self._request("POST", "/msgaudit/groupchat/get", token, {"roomid": roomid})
                members = result.get("room_member_list") or result.get("member_list") or []
                return GroupIdentity(
                    roomid=roomid,
                    channel="internal_group",
                    group_name=str(result.get("roomname") or result.get("name") or ""),
                    member_ids=tuple(str(item.get("userid") or "") for item in members if item),
                    evidence=("externalcontact/groupchat/get 未命中", "msgaudit/groupchat/get 返回成功"),
                )
            except RuntimeError as internal_error:
                raise OutboundBlocked(
                    f"无法确认群聊类型；external={external_error}; internal={internal_error}"
                ) from internal_error

    def push_group_message(self, *, roomid: str, content: str, sender_userid: str) -> dict[str, Any]:
        """推送群发任务到企微（externalcontact/add_msg_template）。

        客户群没有「程序直接发消息」的接口：groupchat/send 实测返回 404。
        企微唯一合规路径是群发任务——推给员工后，员工在企微客户端点一次
        「发送」，消息才会真正进群。
        """
        if not self.send_enabled:
            raise OutboundBlocked("outbound sending is disabled")
        token = self.access_token()
        payload = {
            "chat_type": "group",
            "sender_list": {"userid_list": [sender_userid], "department_list": []},
            "chat_id_list": [roomid],
            "text": {"content": content[:2000]},
        }
        return self._request("POST", "/externalcontact/add_msg_template", token, payload)

    def send_customer_group_text(
        self,
        *,
        identity: GroupIdentity,
        content: str,
        supplier_code: str,
        human_confirmed: bool = False,
        mentioned_list: list[str] | None = None,
    ) -> dict[str, Any]:
        """Send only to an allowlisted external customer group after approval."""
        if identity.channel != "external_customer_group":
            raise OutboundBlocked("当前群聊不是已确认的外部客户群，禁止使用客户群发送接口")
        if not content.strip():
            raise OutboundBlocked("message content is empty")
        allowed_groups = {str(x) for x in (self._cfg.get("allowed_group_ids") or [])}
        allowed_suppliers = {str(x).casefold() for x in (self._cfg.get("allowed_supplier_codes") or [])}
        if identity.roomid not in allowed_groups:
            raise OutboundBlocked("roomid is not in wecom_outbound.allowed_group_ids")
        if str(supplier_code).casefold() not in allowed_suppliers:
            raise OutboundBlocked("supplier_code is not in wecom_outbound.allowed_supplier_codes")
        if not human_confirmed:
            raise OutboundBlocked("human_confirmed=true is required before sending")
        if not self.send_enabled:
            raise OutboundBlocked("outbound sending is disabled; enable config and WECOM_ALLOW_SEND=1")
        token = self.access_token()
        return self._request(
            "POST",
            "/externalcontact/groupchat/send",
            token,
            {
                "chat_id": identity.roomid,
                "msgtype": "text",
                "text": {"content": content, "mentioned_list": mentioned_list or []},
            },
        )
