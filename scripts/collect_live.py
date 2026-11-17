"""Poll the receive-only WeCom Finance SDK and expose a credential-free heartbeat."""
import argparse
import ipaddress
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path

STATUS = Path(os.environ.get("AGENT_HOME", "/state")) / "reports" / "collector-status.json"
PULSE = Path(tempfile.gettempdir()) / "wecom-collector-alive"


def receive(activity):
    # Report a missing or unloadable SDK in the heartbeat as well as an API error.
    try:
        from server_archive_sync import collect_once
    except (ImportError, OSError) as exc:
        exc.collector_stage = "sdk_load"
        raise
    return collect_once(activity=activity)


def poll(*, continuous=True):
    last_success = None
    try:
        previous = json.loads(STATUS.read_text(encoding="utf-8"))
        last_success = previous.get("last_success_at")
        if last_success is None and previous.get("state") in {"connected", "partial"}:
            last_success = previous.get("checked_at")
    except (OSError, ValueError, AttributeError):
        pass

    next_pulse = 0

    def activity():
        nonlocal next_pulse
        if time.monotonic() >= next_pulse:
            PULSE.touch()
            next_pulse = time.monotonic() + 30

    activity()
    try:
        report = receive(activity)
        result = {k: report[k] for k in
                  ("start_seq", "last_seq", "fetched", "inserted", "media_downloaded", "pending_media")}
        result["state"] = "partial" if result["pending_media"] else "connected"
        delay = 60
    except Exception as exc:
        code = getattr(exc, "err_code", None)
        stage = getattr(exc, "collector_stage", None)
        if stage is None:
            if isinstance(exc, ImportError):
                stage = "sdk_load"
            elif isinstance(exc, (sqlite3.Error, OSError)):
                stage = "storage"
            else:
                stage = "unknown"
        result = {"state": "error", "stage": stage, "error_type": type(exc).__name__,
                  "code": code if type(code) is int else None}
        if code == 301042:
            # Retain only the address explicitly identified by WeCom, never the raw error text.
            match = re.search(r"\bfrom ip\s*[:=]?\s*\[?([0-9a-f:.]+)", str(getattr(exc, "err_msg", "")), re.I)
            if match:
                try:
                    result["reported_egress_ip"] = str(ipaddress.ip_address(match[1].rstrip(".")))
                except ValueError:
                    pass
        delay = 180

    stamp = int(time.time())
    result["checked_at"] = stamp
    result["last_success_at"] = stamp if result["state"] != "error" else last_success
    result["next_retry_at"] = stamp + delay if continuous else None
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATUS.with_suffix(".tmp")
    temporary.write_text(json.dumps(result), encoding="utf-8")
    temporary.replace(STATUS)
    print(json.dumps(result), flush=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--healthcheck", action="store_true")
    args = parser.parse_args()
    if args.healthcheck:
        raise SystemExit(int(not PULSE.exists() or time.time() - PULSE.stat().st_mtime > 600))
    logging.disable(logging.CRITICAL)
    while True:
        status = poll(continuous=not args.once)
        if args.once:
            raise SystemExit(int(status["state"] != "connected"))
        time.sleep(max(0, status["next_retry_at"] - time.time()))
