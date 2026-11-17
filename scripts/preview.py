"""Serve the project's SOP report with synthetic data and no external services."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from agent.sop_engine import STEPS
from agent.sop_output import _html


def preview_report() -> bytes:
    steps = []
    for step in STEPS:
        missing_weight = step["seq"] == 3
        steps.append({
            **step,
            "status": "action_required" if missing_weight else "pending",
            "status_label": "待人工确认" if missing_weight else "待执行",
            "completed_count": 0,
            "action_required_count": int(missing_weight),
            "blocked_count": 0,
        })
    batch = {
        "batch_id": "DEMO-001",
        "supplier_name": "示例供应商",
        "supplier_code": "DEMO",
        "batch_status": "待补充资料",
        "steps": steps,
        "skus": [{
            "sku": "DEMO-CHAIR",
            "status": "待补充",
            "gaps": [{"detail": "缺少产品净重"}],
            "ota_remark": "示例数据",
        }],
    }
    report = {
        "run_id": "离线只读预览 · 合成样例",
        "generated_at": "示例快照",
        "data_cutoff": "无线上数据",
        "summary": {"batch_count": 1, "sku_count": 1, "pending_gate_count": 1, "question_count": 1},
        "steps": steps,
        "batches": [batch],
        "gates": [{
            "gate_id": "DEMO-G01", "batch_id": batch["batch_id"], "step": 3,
            "kind": "资料缺失", "title": "确认净重", "status": "待确认",
        }],
        "questions": [{
            "batch_id": batch["batch_id"], "sku": "DEMO-CHAIR",
            "field_label": "产品净重", "question": "这款产品不含包装的净重是多少？",
        }],
    }
    return _html(report).encode("utf-8")


class PreviewHandler(BaseHTTPRequestHandler):
    """Expose only the immutable report and health check."""

    report: bytes

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/":
            body = self.report
            content_type = "text/html; charset=utf-8"
        elif path == "/api/health":
            body = b'{"ok":true,"mode":"offline-preview"}'
            content_type = "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    parser = argparse.ArgumentParser(description="预览一份只含合成数据的 13 步 SOP 报告")
    parser.add_argument("--port", type=int, default=5173)
    parser.add_argument("--container", action="store_true", help="容器内监听，宿主端口通过 Compose 限定在回环地址")
    args = parser.parse_args()
    PreviewHandler.report = preview_report()
    host = "0.0.0.0" if args.container else "127.0.0.1"
    with ThreadingHTTPServer((host, args.port), PreviewHandler) as server:
        print(f"离线预览 http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
