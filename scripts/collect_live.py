"""Poll the receive-only WeCom Finance SDK and expose a credential-free heartbeat."""
import argparse
import json
import logging
import os
import time
from pathlib import Path

from server_archive_sync import collect_once

STATUS = Path(os.environ.get("AGENT_HOME", "/state")) / "reports" / "collector-status.json"


def poll():
    try:
        report = collect_once()
        result = {"state": "connected", **{k: report[k] for k in
                  ("start_seq", "last_seq", "fetched", "inserted", "media_downloaded")}}
    except Exception as exc:
        code = getattr(exc, "err_code", None)
        result = {"state": "error", "error_type": type(exc).__name__,
                  "code": code if isinstance(code, int) else None}
    result["checked_at"] = int(time.time())
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATUS.with_suffix(".tmp")
    temporary.write_text(json.dumps(result), encoding="utf-8")
    temporary.replace(STATUS)
    print(json.dumps(result), flush=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    while True:
        status = poll()
        if args.once:
            raise SystemExit(int(status["state"] != "connected"))
        time.sleep(60 if status["state"] == "connected" else 180)
