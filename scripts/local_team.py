"""Run the team application against a local snapshot with external actions disabled."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from agent.live_archive import start_archive_index
from agent.config import load_settings
from agent.stock_snapshot import import_zero_stock
from agent.team_app import TeamHandler, run
from agent.team_store import Store


class LocalTeamHandler(TeamHandler):
    external_routes = {
        "/api/app_msg/send", "/api/todo/push_groupmsg", "/api/kdocs/write/apply",
        "/api/netdisk/session", "/api/agent/poll", "/api/agent/report",
    }

    def _is_external_route(self) -> bool:
        if urlsplit(self.path).path in self.external_routes:
            self._send_json({"ok": False, "error": "本地快照模式已关闭外部写入与消息发送。"}, 403)
            return True
        return False

    def do_GET(self) -> None:
        if not self._is_external_route():
            super().do_GET()

    def do_POST(self) -> None:
        if not self._is_external_route():
            super().do_POST()


def deny_outgoing_connections(event: str, args: tuple) -> None:
    # Incoming HTTP connections are accepted by the server; all outbound
    # Python socket connections (including any configured model URL) are denied.
    if event in {"socket.connect", "socket.sendto", "socket.sendmsg"}:
        raise PermissionError("外部网络调用已在本地快照模式中禁用")


def main() -> None:
    sys.addaudithook(deny_outgoing_connections)
    private_rules = Path(os.environ.get("AGENT_HOME", "/state")) / "config" / "sop_steps.yaml"
    if private_rules.is_file():
        os.environ.setdefault("SOP_PATH", str(private_rules))
    settings = load_settings()
    store = Store(settings.data_home / "data" / "team.db")
    matched = import_zero_stock(store, settings.db_path, settings.reports_dir)
    print(f"已从本地结构化快照识别零库存：{len(matched)} 个批次。", flush=True)
    start_archive_index(settings, store)
    run(settings, host="0.0.0.0", port=8790, handler_class=LocalTeamHandler)


if __name__ == "__main__":
    main()
