from __future__ import annotations

from .local_paths import state_home

import argparse
import json
import os
import sys
from pathlib import Path

from .config import load_settings
from .netdisk_ota import apply_manifest, build_ota_rows, check_access, inspect_ota_export, write_ota_draft
from .team_store import Store
from .outreach import create_supplier_question_draft, write_draft
from .process import build_report, write_report
from .report_xlsx import write_message_xlsx
from .server_sync import sync_from_read_endpoint, sync_from_server
from .sop_engine import build_sop_run, gate_summary, list_gates, resolve_gate
from .sop_output import write_acceptance_package, write_run_outputs
from .wecom_outbound import WeComOutboundClient


def _print(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _cloud_configured(settings) -> bool:
    """True when the fixed-egress cloud server credentials are present."""
    try:
        cfg = settings.credentials.get("cloud_server") or {}
    except Exception:
        return False
    return all(str(cfg.get(key) or "").strip() for key in ("public_ip", "ssh_user", "ssh_password"))


def _run_bootstrap(args: argparse.Namespace) -> int:
    """Commands that must work on a fresh PC, before any project file exists."""
    from .netdisk_auth import (
        PORTABLE_CREDENTIAL_FILENAME,
        check_portable_bundle,
        unlock_portable_to_local,
    )

    agent_home = state_home()
    if args.command == "netdisk-unlock":
        portable = Path(args.file) if args.file else (agent_home / "config" / PORTABLE_CREDENTIAL_FILENAME)
        local = agent_home / "config" / "netdisk.credentials.enc"
        state = check_portable_bundle(portable)
        if not state.get("exists"):
            _print({"ok": False, "error": f"未找到可移植凭据包: {portable}", "portable": state})
            return 1
        result = unlock_portable_to_local(portable, local)
        if result.get("ok"):
            from .netdisk_auth import ensure_connection
            from .netdisk_ota import check_access
            result["auth"] = ensure_connection(local)
            result["access"] = check_access(f"\\\\{result['host']}\\{result['share']}")
        _print(result)
        return 0 if result.get("ok") else 1

    if args.command == "netdisk-package":
        from .packager import build_employee_package
        reports_dir = Path(os.getenv("AGENT_REPORTS_DIR", str(agent_home / "reports")))
        summary = {}
        run_path = reports_dir / "sop_run.json"
        if run_path.exists():
            try:
                summary = json.loads(run_path.read_text(encoding="utf-8")).get("summary") or {}
            except Exception:
                summary = {}
        result = build_employee_package(
            source_root=Path(__file__).resolve().parents[1],
            data_home=agent_home,
            reports_dir=reports_dir,
            # The deliverable belongs next to the workspace root, not inside
            # reports/: the operator asked for one zip at D://ds level.
            output_dir=Path(os.getenv("AGENT_PACKAGE_OUT", str(agent_home))),
            package_name=args.package_name or None,
            with_media=args.with_media,
            include_runtime=not args.no_runtime,
            portable_credential=Path(args.credential_out) if args.credential_out else None,
            run_summary=summary,
        )
        _print(result)
        return 0
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="企业微信会话存档与资料整理 13 步 SOP 执行器（采集走云服务器；发送/写入需人工确认）")
    parser.add_argument(
        "command",
        choices=[
            "server-sync", "sync", "process", "run", "sop", "review", "confirm", "reject",
            "netdisk-setup", "netdisk-connect", "netdisk-check", "netdisk-apply",
            "ota-import", "folder-audit", "package", "workbench",
            "draft-question", "inspect-group", "send-group-text", "model-test",
            "netdisk-package", "netdisk-unlock", "build-drafts", "list-drafts",
            "team",
        ],
    )
    parser.add_argument("--limit", type=int, default=1000)
    parser.add_argument("--roomid", default="")
    parser.add_argument("--supplier-code", default="")
    parser.add_argument("--supplier-name", default="")
    parser.add_argument("--batch-no", default="")
    parser.add_argument("--fields", default="")
    parser.add_argument("--message", default="")
    parser.add_argument("--draft-path", default="")
    parser.add_argument("--gate-id", default="")
    parser.add_argument("--note", default="")
    parser.add_argument("--status", default="pending")
    parser.add_argument("--batch-id", default="")
    parser.add_argument("--ota-path", default="")
    parser.add_argument("--category", default="")
    parser.add_argument("--file", default="")
    parser.add_argument("--host", default="192.0.2.42")
    parser.add_argument("--share", default="示例企业")
    parser.add_argument("--port", type=int, default=5173)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-sync", action="store_true", help="打开工作台时不先同步云端数据")
    parser.add_argument("--portable", action="store_true", help="凭据以口令加密的可移植包保存，可随员工包分发")
    parser.add_argument("--credential-out", default="", help="可移植凭据包输出路径")
    parser.add_argument("--package-name", default="", help="员工包名称，默认带日期")
    parser.add_argument("--with-media", action="store_true", help="员工包内包含媒体文件（体积显著变大）")
    parser.add_argument("--no-runtime", action="store_true", help="不打包内置 Python 运行时")
    parser.add_argument("--confirm-send", action="store_true", help="显式确认本次外发；仍受配置开关和白名单限制")
    parser.add_argument("--confirm-write", action="store_true", help="显式确认写入网盘；仍要求网盘可访问")
    args = parser.parse_args()
    try:
        # The first-run wizard must work before any project file exists, so
        # it bypasses the normal settings validation.
        if args.command in ("netdisk-unlock", "netdisk-package"):
            return _run_bootstrap(args)
        # The review workbench only reads reports; it must start on packages
        # that ship no WeCom credentials and no archive database.
        settings = load_settings(review_only=args.command == "workbench")
        if args.command == "model-test":
            from .llm_proxy import ProxyClient

            proxy = ProxyClient.from_settings(settings)
            if proxy is not None:
                try:
                    response = proxy.chat([{"role": "user", "content": "回复两个字：可用"}], max_tokens=1500)
                    used = response.get("_model_used") or (response.get("model") or "")
                    content = ((response.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                    _print({"mode": "cloud_proxy", "ok": True, "model_used": used, "reply": content[:60]})
                except Exception as exc:
                    _print({"mode": "cloud_proxy", "ok": False, "error": str(exc)})
                return 0
            from .model_gateway import TokenHubClient, load_tokenhub_config
            gateway = TokenHubClient(load_tokenhub_config(settings.credentials))
            _print(gateway.connectivity())
            return 0
        if args.command == "build-drafts":
            from .orchestrate import build_supplier_drafts, connect_drafts, draft_with_model, upsert_draft
            run_path = settings.reports_dir / "sop_run.json"
            if not run_path.exists():
                raise SystemExit("sop_run.json not found; run `run` first")
            run = json.loads(run_path.read_text(encoding="utf-8"))
            run["batches"] = Store(settings.data_home / "data" / "team.db").allowed_stock_rows(run.get("batches") or [])
            drafts = build_supplier_drafts(run)
            drafts = draft_with_model(drafts, settings=settings, credentials=settings.credentials)
            conn = connect_drafts(settings.db_path)
            for draft in drafts:
                upsert_draft(conn, draft)
            conn.close()
            _print({"draft_count": len(drafts), "drafts": drafts})
            return 0
        if args.command == "list-drafts":
            from .orchestrate import connect_drafts, list_drafts
            conn = connect_drafts(settings.db_path)
            _print(list_drafts(conn, args.status if args.status != "pending" else "all"))
            conn.close()
            return 0
        if args.command == "draft-question":
            fields = [item.strip() for item in args.fields.split(",") if item.strip()]
            draft = create_supplier_question_draft(
                supplier_code=args.supplier_code,
                supplier_name=args.supplier_name,
                batch_no=args.batch_no,
                roomid=args.roomid,
                missing_fields=fields,
            )
            if args.draft_path:
                write_draft(args.draft_path, draft)
            _print(draft.as_dict())
            return 0
        if args.command == "inspect-group":
            client = WeComOutboundClient(settings.credentials)
            _print(client.inspect_group(args.roomid).as_dict())
            return 0
        if args.command == "send-group-text":
            client = WeComOutboundClient(settings.credentials)
            identity = client.inspect_group(args.roomid)
            _print(client.send_customer_group_text(
                identity=identity,
                content=args.message,
                supplier_code=args.supplier_code,
                human_confirmed=args.confirm_send,
            ))
            return 0
        if args.command == "review":
            if args.status == "summary":
                _print(gate_summary(settings))
            else:
                _print(list_gates(settings, args.status))
            return 0
        if args.command in {"confirm", "reject"}:
            if not args.gate_id:
                raise SystemExit("--gate-id is required")
            status = "approved" if args.command == "confirm" else "rejected"
            _print(resolve_gate(settings, args.gate_id, status, args.note))
            return 0
        if args.command == "netdisk-setup":
            import getpass
            from .netdisk_auth import (
                DEFAULT_HOST,
                DEFAULT_SHARE,
                ensure_connection,
                load_credentials,
                mask_username,
                resolve_credential_path,
                save_credentials,
                save_portable_credentials,
            )
            existing = load_credentials(resolve_credential_path()) or {}
            host = input(f"NAS 地址 [{DEFAULT_HOST}]: ").strip() or DEFAULT_HOST
            share = input(f"共享名 [{DEFAULT_SHARE}]: ").strip() or DEFAULT_SHARE
            default_user = str(existing.get("username") or "")
            prompt = f"账号{f'（当前 {mask_username(default_user)}）' if default_user else ''}: "
            username = input(prompt).strip() or default_user
            if not username:
                raise SystemExit("账号不能为空")
            password = getpass.getpass("密码（输入不回显）: ")
            if not password:
                raise SystemExit("密码不能为空")
            confirm = getpass.getpass("再输入一次密码: ")
            if password != confirm:
                raise SystemExit("两次密码不一致")
            if args.portable:
                passphrase = getpass.getpass("设置可移植凭据包口令（员工侧需输入同一口令）: ")
                if not passphrase:
                    raise SystemExit("口令不能为空")
                if passphrase != getpass.getpass("再输入一次口令: "):
                    raise SystemExit("两次口令不一致")
                credential_path = save_portable_credentials(
                    host, share, username, password, passphrase,
                    path=Path(args.credential_out) if args.credential_out else None,
                )
            else:
                credential_path = save_credentials(host, share, username, password)
            auth = ensure_connection(credential_path)
            access = check_access(f"\\\\{host}\\{share}")
            _print({
                "credential_path": str(credential_path),
                "scheme": "portable" if args.portable else "dpapi",
                "username": mask_username(username),
                "auth": auth,
                "access": access,
                "write_policy": "read_only_until_confirmed",
            })
            return 0
        if args.command == "netdisk-connect":
            if not args.file:
                raise SystemExit("--file is required (a text file with 账号/密码 lines)")
            from .netdisk_auth import ensure_connection, mask_username, parse_credential_text, save_credentials
            text = Path(args.file).read_text(encoding="utf-8-sig")
            username, password = parse_credential_text(text)
            if not username or not password:
                raise SystemExit("凭据文件未解析出账号或密码")
            credential_path = save_credentials(args.host, args.share, username, password)
            auth = ensure_connection(credential_path)
            access = check_access(f"\\\\{args.host}\\{args.share}")
            _print({
                "credential_path": str(credential_path),
                "username": mask_username(username),
                "auth": auth,
                "access": access,
                "write_policy": "read_only_until_confirmed",
            })
            return 0
        if args.command == "team":
            # 团队协作系统：注册登录、按岗位分待办、反馈窗口。
            # 与只读归档服务分开端口，互不影响。
            from .team_app import run as run_team

            run_team(settings, port=getattr(args, "port", 8790) or 8790, open_browser=not args.no_browser)
            return 0
        if args.command == "workbench":
            from .web_server import run_workbench

            # Open the page first, sync in the background: waiting for a full
            # refresh before serving made the workbench look broken for minutes.
            run_workbench(
                settings,
                port=args.port,
                open_browser=not args.no_browser,
                auto_sync=not args.no_sync,
            )
            return 0
        if args.command == "netdisk-check":
            _print(check_access(r"\\192.0.2.42\示例企业"))
            return 0
        if args.command == "netdisk-apply":
            run_path = settings.reports_dir / "sop_run.json"
            if not run_path.exists():
                raise SystemExit("sop_run.json not found; run `sop` first")
            run = json.loads(run_path.read_text(encoding="utf-8"))
            manifest = run.get("netdisk", {}).get("manifest") or []
            manifest = Store(settings.data_home / "data" / "team.db").allowed_stock_rows(manifest)
            if args.batch_id:
                manifest = [item for item in manifest if item.get("batch_id") == args.batch_id]
            _print(apply_manifest(manifest, confirm_write=args.confirm_write))
            return 0
        if args.command == "folder-audit":
            if not args.supplier_code:
                raise SystemExit("--supplier-code is required")
            from .naming import plan_folder_normalization
            _print(plan_folder_normalization(r"\\192.0.2.42\示例企业", args.category or "家电", args.supplier_code))
            return 0
        if args.command == "ota-import":
            if not args.ota_path:
                raise SystemExit("--ota-path is required (export the Kingsoft Ota sheet to xlsx first)")
            meta = inspect_ota_export(args.ota_path)
            run_path = settings.reports_dir / "sop_run.json"
            rows = []
            if run_path.exists():
                run = json.loads(run_path.read_text(encoding="utf-8"))
                batches = Store(settings.data_home / "data" / "team.db").allowed_stock_rows(run.get("batches") or [])
                rows = build_ota_rows({"batches": batches})
            output = settings.reports_dir / "ota_draft_from_export.xlsx"
            result = write_ota_draft(output, rows, source_path=args.ota_path, imported_meta=meta)
            _print({"import": meta, "draft": result})
            return 0
        if args.command == "package":
            run_path = settings.reports_dir / "sop_run.json"
            if not run_path.exists():
                raise SystemExit("sop_run.json not found; run `sop` first")
            run = json.loads(run_path.read_text(encoding="utf-8"))
            batches = run.get("batches") or []
            if len(Store(settings.data_home / "data" / "team.db").allowed_stock_rows(batches)) != len(batches):
                raise SystemExit("快照包含被零库存规则暂停的批次，请先运行 sop 重新生成报表。")
            _print(write_acceptance_package(settings, run))
            return 0

        if args.command in ("server-sync", "sync", "run"):
            # The local broadband IP is deliberately not used. Data flows from
            # the fixed-egress cloud server. On an employee PC the read-only
            # HTTP endpoint is used (no SSH password needed); on the dev
            # machine the SSH pull is used.
            if args.command == "run" and not _cloud_configured(settings):
                # Employee PC: try the read-only endpoint first.
                try:
                    _print(sync_from_read_endpoint(settings))
                except Exception as exc:
                    print(f"[提示] 从云端只读接口拉取失败（{exc}），按本地数据快照继续执行。",
                          file=sys.stderr)
            else:
                _print(sync_from_server(settings))
        if args.command in ("process", "run", "sop"):
            # Progress lines are printed to stderr so the .cmd window shows
            # what is happening instead of appearing frozen.
            import time as _time

            _t0 = _time.time()

            def _stage(label: str) -> None:
                print(f"[{_time.time() - _t0:7.1f}s] {label}", file=sys.stderr, flush=True)

            report = build_report(settings)
            _stage("会话与媒体解析完成")
            if args.command in ("process", "run"):
                json_path, md_path = write_report(settings, report)
                xlsx = write_message_xlsx(report, settings.reports_dir)
                _stage("报告与 Excel 已写出")
                print(json.dumps({
                    "report_json": str(json_path),
                    "report_markdown": str(md_path),
                    "report_excel": [xlsx["conversations_xlsx"], xlsx["all_messages_xlsx"]],
                    "report_html": [str(settings.reports_dir / "conversations.html"), str(settings.reports_dir / "all_messages.html")],
                    "message_count": report["message_count"],
                }, ensure_ascii=False, indent=2))
            run = build_sop_run(settings, classification=report)
            _stage("13 步执行完成")
            _print(write_run_outputs(settings, run))
            _stage("报告文件已生成，可以回到工作台刷新")
            print(json.dumps({"sop_summary": run.get("summary")}, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
