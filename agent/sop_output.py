from __future__ import annotations

"""Employee-facing outputs for the SOP run.

Excel is the primary review format.  HTML is a standalone dashboard that can
be opened without a server.  JSON is kept for machine processing and audit.
"""

import json
import shutil
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Iterable

from .config import Settings
from .netdisk_ota import OTA_COLUMNS
from .sop_engine import STEPS, STEP_STATUS_LABELS

SHANGHAI = timezone(timedelta(hours=8))


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "、".join(_text(item) for item in value if _text(item))
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _short(value: Any, limit: int = 1200) -> str:
    raw = _text(value)
    return raw if len(raw) <= limit else raw[: limit - 1] + "…"


def _slim_run(run: dict[str, Any]) -> dict[str, Any]:
    batches = []
    for batch in run.get("batches") or []:
        batches.append({
            "batch_id": batch.get("batch_id"),
            "batch_no": batch.get("batch_no"),
            "supplier_code": batch.get("supplier_code"),
            "supplier_name": batch.get("supplier_name"),
            "category": batch.get("category"),
            "region": batch.get("region"),
            "platform": batch.get("platform"),
            "roomid": batch.get("roomid"),
            "batch_status": batch.get("batch_status"),
            "provided_sku_count": batch.get("provided_sku_count"),
            "actual_organized_sku_count": batch.get("actual_organized_sku_count"),
            "excluded_skus": batch.get("excluded_skus") or [],
            "gate_count": batch.get("gate_count"),
            "steps": batch.get("steps") or [],
            "daily_log": batch.get("daily_log") or {},
            "skus": [
                {
                    "task_id": sku.get("task_id"),
                    "sku": sku.get("sku"),
                    "status": sku.get("status"),
                    "region": sku.get("region"),
                    "platform": sku.get("platform"),
                    "gaps": sku.get("gaps") or [],
                    "fields": {
                        key: value for key, value in (sku.get("fields") or {}).items()
                        if not key.startswith("_")
                    },
                    "ota_remark": sku.get("ota_remark"),
                    "price_calculation": sku.get("price_calculation") or {},
                    "netdisk_path": sku.get("netdisk_path"),
                }
                for sku in batch.get("skus") or []
            ],
            "gates": batch.get("gates") or [],
            "questions": batch.get("questions") or [],
            "changes": batch.get("changes") or [],
            "notification_drafts": batch.get("notification_drafts") or [],
        })
    return {
        "run_id": run.get("run_id"),
        "generated_at": run.get("generated_at"),
        "data_cutoff": run.get("data_cutoff"),
        "summary": run.get("summary") or {},
        "steps": run.get("steps") or [],
        "batches": batches,
        "gates": run.get("gates") or [],
        "unresolved_names": run.get("unresolved_names") or [],
        "netdisk": run.get("netdisk") or {},
        "naming": run.get("naming") or {},
    }


def write_run_outputs(settings: Settings, run: dict[str, Any]) -> dict[str, str]:
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    # Raw chat evidence may contain a pasted credential; mask it before any
    # report file is written.
    from .redact import redact_payload, secret_values

    try:
        credentials = settings.credentials
    except Exception:
        credentials = {}
    secrets = secret_values(credentials, settings.data_home)
    if secrets:
        run = redact_payload(run, secrets)
    run_json = settings.reports_dir / "sop_run.json"
    gates_json = settings.reports_dir / "gates.json"
    run_md = settings.reports_dir / "sop_run.md"
    run_html = settings.reports_dir / "sop_run.html"
    run_xlsx = settings.reports_dir / "sop_run.xlsx"

    # Compact JSON: the workbench loads this file on every page view, and
    # pretty-printing doubled it to ~47 MB for no benefit.
    run_json.write_text(json.dumps(run, ensure_ascii=False, separators=(",", ":"), default=str), encoding="utf-8")
    gates_json.write_text(json.dumps(run.get("gates") or [], ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    run_md.write_text(_markdown(run), encoding="utf-8")
    run_html.write_text(_html(run), encoding="utf-8")
    _xlsx(run, run_xlsx)

    # Keep the existing employee review report as the main entry point and
    # attach a compact SOP view for the workbench.
    latest_path = settings.reports_dir / "latest.json"
    if latest_path.exists():
        try:
            latest = json.loads(latest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            latest = {}
        latest["sop_run"] = _slim_run(run)
        latest_path.write_text(json.dumps(latest, ensure_ascii=False, separators=(",", ":"), default=str), encoding="utf-8")
    return {
        "sop_run_json": str(run_json),
        "sop_run_markdown": str(run_md),
        "sop_run_html": str(run_html),
        "sop_run_xlsx": str(run_xlsx),
        "gates_json": str(gates_json),
    }


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------


def _markdown(run: dict[str, Any]) -> str:
    summary = run.get("summary") or {}
    lines = [
        "# 供应商资料整理｜13 步自动执行报告",
        "",
        f"- 运行编号：{run.get('run_id')}",
        f"- 生成时间：{run.get('generated_at')}",
        f"- 数据截止：{run.get('data_cutoff')}",
        f"- 批次：{summary.get('batch_count')}；SKU：{summary.get('sku_count')}；待人工确认：{summary.get('pending_gate_count')}；缺口问题：{summary.get('question_count')}",
        f"- 网盘：{'可访问' if summary.get('netdisk_accessible') else '不可访问 — ' + str(summary.get('netdisk_error') or '')}",
        f"- Ota 草稿：{summary.get('ota_draft')}（{summary.get('ota_rows')} 行）",
        "",
        "## 13 步执行总览",
        "",
        "| 序号 | 步骤 | 自动执行 | 状态 | 已自动完成批次 | 待确认批次 | 阻塞批次 |",
        "|---|---|---|---|---|---|---|",
    ]
    for step in run.get("steps") or []:
        lines.append(
            f"| {step.get('seq')} | {step.get('title')} | {step.get('execution')} | "
            f"{step.get('status_label')} | {step.get('completed_count')} | {step.get('action_required_count')} | {step.get('blocked_count')} |"
        )
    lines.extend(["", "## 批次明细", ""])
    for batch in run.get("batches") or []:
        lines.append(f"### {batch.get('batch_id')} · {batch.get('supplier_name') or '供应商待确认'}")
        lines.append("")
        lines.append(f"- 供应商代码：{batch.get('supplier_code') or '待确认'}")
        lines.append(f"- 批次：{batch.get('batch_no') or '待确认'}；类目：{batch.get('category') or '待确认'}；区域：{batch.get('region') or '待确认'}；平台：{batch.get('platform') or '待确认'}")
        lines.append(f"- 群聊：{batch.get('roomid') or '未定位'}；状态：{batch.get('batch_status')}；SKU：{len(batch.get('skus') or [])}")
        lines.append(f"- 提供 SKU：{batch.get('provided_sku_count') or '未取得'}；实际整理：{batch.get('actual_organized_sku_count') or 0}；不整理：{len(batch.get('excluded_skus') or [])}")
        lines.append("")
        lines.append("| SKU | 状态 | 关键缺口 | 人工确认 |")
        lines.append("|---|---|---|---|")
        for sku in batch.get("skus") or []:
            gaps = "；".join(str(gap.get("detail") or "") for gap in (sku.get("gaps") or [])[:4])
            gate_count = len([gate for gate in batch.get("gates") or [] if not gate.get("sku") or gate.get("sku") == sku.get("sku")])
            lines.append(f"| {sku.get('sku')} | {sku.get('status')} | {_short(gaps, 160)} | {gate_count} |")
        lines.append("")
        lines.append("**13 步状态**")
        lines.append("")
        for step in batch.get("steps") or []:
            lines.append(f"- {step.get('seq')}. {step.get('title')} — **{step.get('status_label')}**；{_short('；'.join(str(item) for item in step.get('evidence') or []), 260)}")
        lines.append("")
    lines.extend(["## 人工确认队列", "", "| Gate | 批次 | 步骤 | 类型 | 标题 | 状态 |", "|---|---|---|---|---|---|"])
    for gate in run.get("gates") or []:
        lines.append(f"| {gate.get('gate_id')} | {gate.get('batch_id')} | {gate.get('step')} | {gate.get('kind')} | {gate.get('title')} | {gate.get('status')} |")
    lines.append("")
    lines.append("## 缺口与追问")
    lines.append("")
    for question in run.get("questions") or []:
        lines.append(f"- [{question.get('batch_id')} / {question.get('sku')}] {question.get('field_label')}：{question.get('question')}")
    lines.append("")
    lines.append("## 变更与价格提醒")
    lines.append("")
    for change in run.get("changes") or []:
        lines.append(f"- [{change.get('batch_id')} / {change.get('sku')}] {change.get('field')}：{change.get('summary')}（{change.get('status')}）")
    if not run.get("changes"):
        lines.append("- 未检测到可追溯的变更")
    lines.append("")
    lines.append("## 命名与归档计划")
    lines.append("")
    plan = run.get("naming", {}).get("plan") or run.get("netdisk", {}).get("manifest") or []
    if plan:
        lines.append("| 批次 | SKU | 原始文件名 | 目标文件名 | 角色 | 问题 |")
        lines.append("|---|---|---|---|---|---|")
        for item in plan:
            lines.append(f"| {item.get('batch_id')} | {item.get('sku')} | {item.get('original_name') or item.get('file_name')} | `{item.get('file_name')}` | {item.get('role')} | {_short('；'.join(item.get('issues') or []), 160)} |")
    else:
        lines.append("- 无供应商文件")
    lines.append("")
    lines.append("---")
    lines.append("说明：本报告中的发送、外部写入、价格承诺和不确定项均只生成草稿/待确认，不自动执行。")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------


def _html(run: dict[str, Any]) -> str:
    summary = run.get("summary") or {}
    step_rows = "".join(
        f"<tr><td>{step.get('seq')}</td><td>{_escape(step.get('title'))}</td><td>{_escape(step.get('execution'))}</td>"
        f"<td><span class='badge {step.get('status')}'>{_escape(step.get('status_label'))}</span></td>"
        f"<td>{step.get('completed_count')}</td><td>{step.get('action_required_count')}</td><td>{step.get('blocked_count')}</td></tr>"
        for step in run.get("steps") or []
    )
    batch_cards = []
    for batch in run.get("batches") or []:
        steps = "".join(
            f"<div class='step {step.get('status')}'><b>{step.get('seq')}</b> {_escape(step.get('title'))}"
            f"<span>{_escape(step.get('status_label'))}</span></div>"
            for step in batch.get("steps") or []
        )
        sku_rows = "".join(
            f"<tr><td>{_escape(sku.get('sku'))}</td><td><span class='badge {('ok' if sku.get('status') == '可上传' else 'warn')}'>{_escape(sku.get('status'))}</span></td>"
            f"<td>{_escape('；'.join(str(gap.get('detail') or '') for gap in (sku.get('gaps') or [])[:3]))}</td>"
            f"<td>{_escape(sku.get('ota_remark'))}</td></tr>"
            for sku in batch.get("skus") or []
        )
        batch_cards.append(
            f"<section class='card'><h2>{_escape(batch.get('batch_id'))} · {_escape(batch.get('supplier_name') or '供应商待确认')}"
            f"<span class='badge {'ok' if batch.get('batch_status') == '可上传' else 'warn'}'>{_escape(batch.get('batch_status'))}</span></h2>"
            f"<p class='muted'>供应商 {_escape(batch.get('supplier_code') or '待确认')}｜类目 {_escape(batch.get('category') or '待确认')}｜区域 {_escape(batch.get('region') or '待确认')}｜平台 {_escape(batch.get('platform') or '待确认')}｜群聊 {_escape(batch.get('roomid') or '未定位')}</p>"
            f"<div class='steps'>{steps}</div>"
            f"<table><thead><tr><th>SKU</th><th>状态</th><th>主要缺口</th><th>Ota 备注</th></tr></thead><tbody>{sku_rows}</tbody></table></section>"
        )
    gate_rows = "".join(
        f"<tr><td><code>{_escape(gate.get('gate_id'))}</code></td><td>{_escape(gate.get('batch_id'))}</td><td>{gate.get('step')}</td>"
        f"<td>{_escape(gate.get('kind'))}</td><td>{_escape(gate.get('title'))}</td><td>{_escape(gate.get('status'))}</td></tr>"
        for gate in run.get("gates") or []
    )
    question_rows = "".join(
        f"<tr><td>{_escape(question.get('batch_id'))}</td><td>{_escape(question.get('sku'))}</td>"
        f"<td>{_escape(question.get('field_label'))}</td><td>{_escape(question.get('question'))}</td></tr>"
        for question in run.get("questions") or []
    )
    change_rows = "".join(
        f"<tr><td>{_escape(change.get('batch_id'))}</td><td>{_escape(change.get('sku'))}</td><td>{_escape(change.get('field'))}</td>"
        f"<td>{_escape(change.get('summary'))}</td><td>{_escape(change.get('status'))}</td></tr>"
        for change in run.get("changes") or []
    )
    naming_rows = "".join(
        f"<tr><td>{_escape(item.get('batch_id'))}</td><td>{_escape(item.get('sku'))}</td>"
        f"<td>{_escape(item.get('original_name') or item.get('file_name'))}</td><td><code>{_escape(item.get('file_name'))}</code></td>"
        f"<td>{_escape(item.get('role'))}</td><td>{_escape('；'.join(item.get('issues') or []))}</td></tr>"
        for item in (run.get("naming", {}).get("plan") or run.get("netdisk", {}).get("manifest") or [])
    )
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>13步自动执行报告</title>
<style>
:root{{--bg:#f6f7f9;--card:#fff;--text:#1f2937;--muted:#6b7280;--line:#e5e7eb;--blue:#1f4e78;--green:#dcfce7;--amber:#fef3c7;--red:#fee2e2}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--text);font-family:"Microsoft YaHei","Segoe UI",sans-serif;line-height:1.55}}
header{{background:var(--blue);color:#fff;padding:26px 32px}}h1{{margin:0 0 6px;font-size:24px}}header p{{margin:0;opacity:.9}}
main{{max-width:1320px;margin:22px auto;padding:0 22px}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:18px 0}}
.metric{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}}
.metric b{{display:block;font-size:24px;color:var(--blue)}}.metric span{{color:var(--muted);font-size:13px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;margin:18px 0}}
.card h2{{margin:0 0 8px;font-size:19px}}.muted{{color:var(--muted);font-size:13px}}
table{{width:100%;border-collapse:collapse;margin:12px 0;font-size:13px}}th,td{{border-bottom:1px solid var(--line);padding:8px 9px;text-align:left;vertical-align:top}}
th{{background:#f1f5f9;font-weight:600}}
.badge{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;margin-left:6px;background:#e5e7eb}}
.badge.completed,.badge.ok{{background:var(--green);color:#166534}}.badge.action_required,.badge.warn{{background:var(--amber);color:#92400e}}
.badge.blocked,.badge.pending{{background:var(--red);color:#991b1b}}
.steps{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px;margin:12px 0}}
.step{{border:1px solid var(--line);border-radius:9px;padding:8px 10px;font-size:12px;background:#fafafa}}
.step b{{color:var(--blue)}}.step span{{display:block;color:var(--muted);margin-top:2px}}
.step.completed{{border-left:4px solid #16a34a}}.step.action_required{{border-left:4px solid #d97706}}.step.blocked{{border-left:4px solid #dc2626}}
code{{background:#f1f5f9;padding:1px 5px;border-radius:4px;font-size:12px}}
.note{{background:#fff7ed;border:1px solid #fed7aa;border-radius:10px;padding:12px 14px;color:#7c2d12;font-size:13px}}
@media print{{body{{background:#fff}}header{{background:#fff;color:#000;border-bottom:2px solid #000}}.card{{break-inside:avoid}}}}
</style></head><body>
<header><h1>供应商资料整理｜13 步自动执行报告</h1>
<p>运行 {_escape(run.get('run_id'))}｜生成 {_escape(run.get('generated_at'))}｜数据截止 {_escape(run.get('data_cutoff'))}</p></header>
<main>
<div class="cards">
<div class="metric"><b>{summary.get('batch_count',0)}</b><span>批次</span></div>
<div class="metric"><b>{summary.get('sku_count',0)}</b><span>SKU</span></div>
<div class="metric"><b>{summary.get('question_count',0)}</b><span>缺口问题</span></div>
<div class="metric"><b>{summary.get('pending_gate_count',0)}</b><span>待人工确认</span></div>
<div class="metric"><b>{summary.get('price_alert_count',0)}</b><span>价格提醒</span></div>
<div class="metric"><b>{'可访问' if summary.get('netdisk_accessible') else '不可访问'}</b><span>网盘</span></div>
</div>
<div class="note">自动执行范围：批次识别、身份核验、字段提取、Excel/图片/PDF 检查、价格候选计算、缺口问题、Ota 草稿、网盘清单、通知草稿。发送、外部写入、价格承诺和不确定项一律进入人工确认队列，不自动执行。</div>
<section class="card"><h2>13 步执行总览</h2>
<table><thead><tr><th>序号</th><th>步骤</th><th>自动执行方式</th><th>状态</th><th>已自动完成</th><th>待确认</th><th>阻塞</th></tr></thead><tbody>{step_rows}</tbody></table></section>
{''.join(batch_cards)}
<section class="card"><h2>人工确认队列</h2>
<table><thead><tr><th>Gate</th><th>批次</th><th>步骤</th><th>类型</th><th>标题</th><th>状态</th></tr></thead><tbody>{gate_rows or '<tr><td colspan="6">无</td></tr>'}</tbody></table></section>
<section class="card"><h2>缺口与追问</h2>
<table><thead><tr><th>批次</th><th>SKU</th><th>字段</th><th>追问</th></tr></thead><tbody>{question_rows or '<tr><td colspan="4">无</td></tr>'}</tbody></table></section>
<section class="card"><h2>变更与价格提醒</h2>
<table><thead><tr><th>批次</th><th>SKU</th><th>字段</th><th>变更</th><th>状态</th></tr></thead><tbody>{change_rows or '<tr><td colspan="5">未检测到可追溯的变更</td></tr>'}</tbody></table></section>
<section class="card"><h2>命名与归档计划</h2>
<table><thead><tr><th>批次</th><th>SKU</th><th>原始文件名</th><th>目标文件名</th><th>角色</th><th>问题</th></tr></thead><tbody>{naming_rows or '<tr><td colspan="6">无供应商文件</td></tr>'}</tbody></table></section>
</main></body></html>"""


def _escape(value: Any) -> str:
    raw = _text(value)
    return (
        raw.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;").replace("'", "&#39;")
    )


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------


def _xlsx(run: dict[str, Any], path: Path) -> None:
    try:
        import openpyxl  # type: ignore
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except Exception:
        return

    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(color="FFFFFF", bold=True)
    wrap = Alignment(vertical="top", wrap_text=True)

    def add_sheet(name: str, headers: list[tuple[str, int]], rows: Iterable[list[Any]]) -> None:
        sheet = workbook.create_sheet(name)
        for index, (header, width) in enumerate(headers, start=1):
            cell = sheet.cell(row=1, column=index, value=header)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            sheet.column_dimensions[get_column_letter(index)].width = width
        count = 0
        for row_index, row in enumerate(rows, start=2):
            for column, value in enumerate(row, start=1):
                cell = sheet.cell(row=row_index, column=column, value=_short(value))
                cell.alignment = wrap
            count = row_index
        sheet.freeze_panes = "A2"
        if count >= 2:
            sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{count}"

    summary = run.get("summary") or {}
    add_sheet("批次总览", [
        ("批次编号", 18), ("供应商代码", 12), ("供应商", 28), ("类目", 12), ("区域", 10), ("平台", 12),
        ("群聊 roomid", 30), ("批次状态", 12), ("提供SKU", 9), ("实际整理", 9), ("确认不整理", 10),
        ("人工确认", 9), ("数据截止", 20),
    ], [
        [batch.get("batch_id"), batch.get("supplier_code"), batch.get("supplier_name"), batch.get("category"),
         batch.get("region"), batch.get("platform"), batch.get("roomid"), batch.get("batch_status"),
         batch.get("provided_sku_count"), batch.get("actual_organized_sku_count"), len(batch.get("excluded_skus") or []),
         batch.get("gate_count"), batch.get("data_cutoff")]
        for batch in run.get("batches") or []
    ])

    add_sheet("SKU明细", [
        ("任务ID", 32), ("批次", 18), ("SKU", 20), ("状态", 12), ("库存", 9), ("产品尺寸", 16), ("包装尺寸", 16),
        ("净重", 9), ("毛重", 9), ("自提DDP", 10), ("一件代发", 10), ("颜色", 12), ("产品链接", 32),
        ("包装语言", 16), ("认证", 20), ("说明书", 24), ("图片数", 8), ("Ota备注", 26), ("网盘目录", 40),
    ], [
        [
            sku.get("task_id"), sku.get("batch_id"), sku.get("sku"), sku.get("status"),
            (sku.get("fields") or {}).get("stock"), (sku.get("fields") or {}).get("product_dimensions"),
            (sku.get("fields") or {}).get("package_dimensions"), (sku.get("fields") or {}).get("net_weight"),
            (sku.get("fields") or {}).get("gross_weight"), (sku.get("fields") or {}).get("pickup_ddp_price"),
            (sku.get("fields") or {}).get("dropship_price"), (sku.get("fields") or {}).get("product_color"),
            (sku.get("fields") or {}).get("product_link"), (sku.get("fields") or {}).get("packaging_language"),
            (sku.get("fields") or {}).get("certifications"), (sku.get("fields") or {}).get("manual_path"),
            len([item for item in sku.get("media") or [] if item.get("category") == "image" and item.get("sender_role") == "supplier"]),
            sku.get("ota_remark"), sku.get("netdisk_path"),
        ]
        for sku in run.get("skus") or []
    ])

    add_sheet("价格计算", [
        ("批次", 18), ("SKU", 20), ("平台", 12), ("状态", 12), ("产品单价", 10), ("运费", 10),
        ("VAT率", 8), ("手续费率", 9), ("DDP候选", 12), ("一件代发候选", 12), ("库存", 9), ("库存调0", 9),
        ("公式", 60), ("说明", 60),
    ], [
        [
            sku.get("batch_id"), sku.get("sku"), (sku.get("price_calculation") or {}).get("platform"),
            (sku.get("price_calculation") or {}).get("status"),
            (sku.get("price_calculation") or {}).get("unit_price"),
            (sku.get("price_calculation") or {}).get("freight"),
            (sku.get("price_calculation") or {}).get("vat_rate"),
            (sku.get("price_calculation") or {}).get("fee_rate"),
            (sku.get("price_calculation") or {}).get("ddp"),
            (sku.get("price_calculation") or {}).get("dropship"),
            (sku.get("price_calculation") or {}).get("stock"),
            "是" if (sku.get("price_calculation") or {}).get("stock_zeroed") else "否",
            (sku.get("price_calculation") or {}).get("formula"),
            (sku.get("price_calculation") or {}).get("note") or (sku.get("price_calculation") or {}).get("reason"),
        ]
        for sku in run.get("skus") or []
    ])

    add_sheet("13步执行", [
        ("批次", 18), ("序号", 6), ("步骤", 28), ("自动执行方式", 34), ("状态", 12), ("证据/说明", 80), ("Gate", 50),
    ], [
        [batch.get("batch_id"), step.get("seq"), step.get("title"), step.get("execution"), step.get("status_label"),
         "；".join(str(item) for item in step.get("evidence") or []), "、".join(step.get("gate_ids") or [])]
        for batch in run.get("batches") or [] for step in batch.get("steps") or []
    ])

    add_sheet("缺口与追问", [
        ("批次", 18), ("SKU", 20), ("字段", 16), ("严重度", 9), ("问题", 70), ("追问", 80), ("证据", 50),
    ], [
        [question.get("batch_id"), question.get("sku"), question.get("field_label"), question.get("severity"),
         question.get("issue"), question.get("question"), question.get("evidence")]
        for question in run.get("questions") or []
    ])

    add_sheet("人工确认", [
        ("Gate", 16), ("批次", 18), ("SKU", 20), ("步骤", 6), ("类型", 12), ("标题", 42), ("详情", 80), ("状态", 10),
    ], [
        [gate.get("gate_id"), gate.get("batch_id"), gate.get("sku"), gate.get("step"), gate.get("kind"),
         gate.get("title"), gate.get("detail"), gate.get("status")]
        for gate in run.get("gates") or []
    ])

    if run.get("ota_rows"):
        headers = [(header, width) for _key, header, width in OTA_COLUMNS]
        keys = [key for key, _header, _width in OTA_COLUMNS]
        add_sheet("Ota草稿", headers, [[row.get(key) for key in keys] for row in run.get("ota_rows") or []])

    naming_plan = run.get("naming", {}).get("plan") or run.get("netdisk", {}).get("manifest") or []
    add_sheet("命名与归档", [
        ("批次", 18), ("SKU", 20), ("原始文件名", 40), ("目标文件名", 32), ("类别", 12), ("角色", 16),
        ("序号", 6), ("命名状态", 12), ("问题", 70), ("目标目录", 50), ("源文件", 50), ("SHA256", 20),
    ], [
        [
            item.get("batch_id"), item.get("sku"), item.get("original_name") or item.get("file_name"),
            item.get("file_name"), item.get("category"), item.get("role"), item.get("order"),
            item.get("naming_status"), "；".join(item.get("issues") or []), item.get("target"),
            item.get("source"), item.get("sha256"),
        ]
        for item in naming_plan
    ])

    add_sheet("文件合规", [
        ("批次", 18), ("SKU", 20), ("文件名", 40), ("类别", 12), ("发送人", 12), ("身份", 10), ("格式", 8),
        ("宽", 7), ("高", 7), ("比例", 8), ("检查结果", 90), ("路径", 50),
    ], [
        [
            batch.get("batch_id"), sku.get("sku"), item.get("file_name"), item.get("category"),
            item.get("sender"), item.get("sender_role"), item.get("format"), item.get("width"), item.get("height"),
            item.get("ratio"),
            "；".join(f"{check.get('label')}:{check.get('status')}" for check in item.get("checks") or []),
            item.get("file_path"),
        ]
        for batch in run.get("batches") or [] for sku in batch.get("skus") or [] for item in sku.get("media") or []
    ])

    add_sheet("变更与提醒", [
        ("批次", 18), ("SKU", 20), ("字段", 14), ("旧值", 20), ("新值", 24), ("摘要", 60), ("来源", 16),
        ("已通知", 8), ("状态", 20),
    ], [
        [change.get("batch_id"), change.get("sku"), change.get("field"), change.get("old_value"), change.get("new_value"),
         change.get("summary"), change.get("source"), "是" if change.get("already_notified") else "否", change.get("status")]
        for change in run.get("changes") or []
    ])

    add_sheet("每日进度", [
        ("日期", 12), ("处理人", 10), ("供应商", 12), ("批次", 18), ("提供SKU", 9), ("实际整理", 9),
        ("不整理", 8), ("当前步骤", 8), ("阻塞原因", 60), ("缺口问题", 9), ("待确认", 8), ("下一步", 40),
        ("Member2bd80通知", 24), ("写入状态", 24),
    ], [
        [log.get("date"), log.get("owner"), log.get("supplier_code"), log.get("batch_no"), log.get("provided_sku_count"),
         log.get("actual_organized_sku_count"), log.get("excluded_sku_count"), log.get("current_step"), log.get("blockers"),
         log.get("open_questions"), log.get("pending_gates"), log.get("next_step"), log.get("alice_notification_status"),
         log.get("write_status")]
        for log in (batch.get("daily_log") for batch in run.get("batches") or [])
    ])

    add_sheet("证据索引", [
        ("批次", 18), ("SKU", 20), ("字段", 18), ("时间", 24), ("发送人", 14), ("角色", 10), ("原文", 90), ("消息ID", 30),
    ], [
        [batch.get("batch_id"), sku.get("sku"), field, evidence.get("time"), evidence.get("sender"),
         evidence.get("role"), evidence.get("text"), evidence.get("msgid")]
        for batch in run.get("batches") or [] for sku in batch.get("skus") or []
        for field, items in (sku.get("evidence") or {}).items() for evidence in (items or [])
    ])

    workbook.save(path)


# ---------------------------------------------------------------------------
# Acceptance package
# ---------------------------------------------------------------------------


def write_acceptance_package(
    settings: Settings,
    run: dict[str, Any],
    *,
    source_root: Path | None = None,
    package_name: str | None = None,
) -> dict[str, str]:
    root = settings.reports_dir / (package_name or f"员工现场验收版-{datetime.now(SHANGHAI).strftime('%Y%m%d')}")
    if root.exists():
        shutil.rmtree(root)
    (root / "reports").mkdir(parents=True)
    (root / "frontend").mkdir(parents=True)
    (root / "sop").mkdir(parents=True)
    source_root = source_root or Path(__file__).resolve().parents[1]
    frontend_src = source_root / "frontend"
    if frontend_src.exists():
        shutil.copytree(frontend_src, root / "frontend", dirs_exist_ok=True)
    docs_src = source_root / "docs"
    if docs_src.exists():
        shutil.copytree(docs_src, root / "docs", dirs_exist_ok=True)
    for name in ("latest.json", "sop_run.json", "sop_run.xlsx", "sop_run.html", "sop_run.md", "gates.json",
                 "conversations.xlsx", "conversations.html", "all_messages.xlsx", "all_messages.html"):
        source = settings.reports_dir / name
        if source.exists():
            shutil.copy2(source, root / "reports" / name)
    ota = settings.reports_dir / "ota_draft.xlsx"
    if ota.exists():
        shutil.copy2(ota, root / "reports" / "ota_draft.xlsx")
    sop_source = source_root / "sop" / "sop_steps.yaml"
    if sop_source.exists():
        shutil.copy2(sop_source, root / "sop" / "sop_steps.yaml")

    # The workbench needs its API backend, so ship the code + runtime and
    # start the real local server instead of opening the HTML file directly.
    if (source_root / "agent").exists():
        shutil.copytree(source_root / "agent", root / "agent", ignore=shutil.ignore_patterns("__pycache__"))
    runtime_python = source_root / "runtime" / "python"
    if runtime_python.exists():
        shutil.copytree(runtime_python, root / "runtime" / "python")
    deps = source_root / "work" / "deps3"
    if deps.exists():
        shutil.copytree(deps, root / "work" / "deps3")

    (root / "启动审核工作台.cmd").write_text(
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "title 示例企业资料整理智能体 - 审核工作台\r\n"
        "cd /d \"%~dp0\"\r\n"
        "if not exist \"runtime\\python\\python.exe\" (\r\n"
        "  echo [提示] 本包未内置运行时，将直接打开静态工作台（无法落库审核结果）。\r\n"
        "  start \"\" \"%~dp0frontend\\index.html\"\r\n"
        "  exit /b 0\r\n"
        ")\r\n"
        "set \"AGENT_HOME=%~dp0\"\r\n"
        "set \"PYTHONPATH=%~dp0work\\deps3;%~dp0\"\r\n"
        "\"runtime\\python\\python.exe\" -m agent.cli workbench --port 5173\r\n",
        encoding="utf-8",
    )
    (root / "启动13步报告.cmd").write_text(
        "@echo off\r\nstart \"\" \"%~dp0reports\\sop_run.html\"\r\n", encoding="utf-8"
    )
    (root / "员工现场使用说明.md").write_text(_package_readme(run), encoding="utf-8")

    # The archive contains raw chat history in which a real credential was
    # pasted once. Mask it before the package leaves the machine.
    from .redact import (
        redact_database,
        redact_text_file,
        redact_workbook,
        secret_values,
    )

    try:
        credentials = json.loads(settings.credentials_path.read_text(encoding="utf-8"))
    except Exception:
        credentials = {}
    secrets = secret_values(credentials, settings.data_home)
    redactions = {"cells": 0, "files": 0}
    if secrets:
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            suffix = path.suffix.lower()
            if suffix == ".db":
                redactions["cells"] += redact_database(path, secrets)
            elif suffix == ".xlsx":
                redactions["cells"] += redact_workbook(path, secrets)
            elif suffix in (".json", ".html", ".md", ".txt", ".csv", ".yaml", ".yml"):
                if redact_text_file(path, secrets):
                    redactions["files"] += 1
    archive = settings.reports_dir / f"{root.name}.zip"
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zip_file:
        for path in root.rglob("*"):
            if path.is_file():
                zip_file.write(path, path.relative_to(root.parent))
    return {
        "directory": str(root),
        "zip": str(archive),
        "readme": str(root / "员工现场使用说明.md"),
        "redactions": redactions,
    }


def _package_readme(run: dict[str, Any]) -> str:
    summary = run.get("summary") or {}
    return f"""# 示例企业资料整理智能体｜员工现场验收版

运行编号：{run.get('run_id')}
数据截止：{run.get('data_cutoff')}
批次：{summary.get('batch_count')}｜SKU：{summary.get('sku_count')}｜待人工确认：{summary.get('pending_gate_count')}｜缺口问题：{summary.get('question_count')}

## 怎么看

1. 双击 `启动13步报告.cmd`，浏览器打开 `reports\\sop_run.html`。这是 13 步自动执行的主报告。
2. 双击 `启动审核工作台.cmd`，启动本地工作台（浏览器自动打开 `http://127.0.0.1:5173`）。
   - 工作台直接读取真实 `reports\\sop_run.json`，顶部指标卡显示真实批次/SKU/待确认数。
   - 在「审核队列」点开任意一条，右侧抽屉展示证据（原始消息、发送人、角色、时间、附件），可直接「通过 / 驳回」并写备注，结果落库。
   - 若本包未内置运行时，脚本会退化为直接打开静态页面，此时可用右上角「导入 JSON」选择 `reports\\sop_run.json` 查看（审核结果不落库）。
3. 逐条核对 `reports\\sop_run.xlsx`：批次总览、SKU 明细、13 步执行、缺口与追问、人工确认、Ota 草稿、文件合规、变更与提醒、每日进度、证据索引。
4. `reports\\conversations.xlsx` / `all_messages.xlsx` 用于回看原始消息、发送人、时间、附件和图片。

## 自动执行与人工确认

- 自动执行：批次识别、身份核验、字段提取、Excel/图片/PDF 检查、价格候选计算、缺口问题、Ota 草稿、网盘清单、通知草稿、每日进度草稿。
- 人工确认：所有发送（供应商追问、运营通知、Member2bd80 通知、产品信息/库存更新通知群、价格变动提醒）、外部写入（金山 Ota 表、后端日志、网盘）、价格承诺、认证适用性、图片同款、收款账号等不确定项。
- 人工确认队列在 `reports\\gates.json`，也可在 `sop_run.xlsx` 的“人工确认”工作表查看。

## 数据与权限

- 本包不包含企业微信密钥、私钥、服务器密码、原始数据库或聊天媒体文件。
- Ota 表为金山在线表：先导出 xlsx，运行 `ota-import` 生成草稿，人工核对后再导入金山在线表。
- 网盘 `\\\\192.0.2.42\\示例企业` 由公司人为控制权限；本包只生成上传清单，不写网盘。
- 当前只有 Memberdcc74 一个会话存档席位，供应商沟通身份固定为示例成员e13c。

## 已知边界

- 会话存档只读；发送能力需单独配置企业微信应用凭据和人工闸门。
- 缺少供应商 Excel/Ota 导出/网盘权限时，对应步骤会进入“待确认”或“阻塞”，不会用猜测值补齐。
"""


def collect_pending_gates(run: dict[str, Any]) -> list[dict[str, Any]]:
    return [gate for gate in run.get("gates") or [] if gate.get("status") == "pending"]
