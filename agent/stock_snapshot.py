"""Discover explicit zero inventory in structured local snapshots."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .team_store import Store


def _epoch(value):
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone(timedelta(hours=8)))
    return when.timestamp()


def _read_object(raw):
    try:
        result = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def _report_rows(path):
    if not path.is_file():
        return
    report = _read_object(path.read_bytes())
    report = report.get("sop_run", report)
    if not isinstance(report, dict):
        return
    stamp = report.get("generated_at") or report.get("data_cutoff")
    for batch in report.get("batches") or []:
        if not isinstance(batch, dict) or batch.get("unassigned"):
            continue
        for row in batch.get("skus") or []:
            if isinstance(row, dict):
                yield batch.get("batch_id"), row.get("sku"), stamp, row
    for row in report.get("skus") or []:
        if isinstance(row, dict):
            yield row.get("batch_id"), row.get("sku"), stamp, row


def _database_rows(path, *, archive):
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if archive and {"sop_tasks", "sop_runs"} <= tables:
            # Tasks can be regenerated for a subset of batches. Old SKU rows
            # remain in SQLite, so choose one latest completed run per batch.
            sql = """WITH ranked AS (
                         SELECT t.batch_id,t.run_id,
                                row_number() OVER (PARTITION BY t.batch_id
                                                   ORDER BY r.generated_at DESC,r.rowid DESC) AS rank
                         FROM sop_tasks t JOIN sop_runs r ON t.run_id=r.run_id
                         GROUP BY t.batch_id,t.run_id
                     )
                     SELECT t.batch_id,t.sku,t.updated_at,t.payload_json
                     FROM sop_tasks t JOIN ranked r
                     ON t.batch_id=r.batch_id AND t.run_id=r.run_id AND r.rank=1"""
            for batch, sku, stamp, raw in db.execute(sql):
                yield batch, sku, stamp, _read_object(raw)
        elif archive and "sop_snapshots" in tables:
            for key, stamp, raw in db.execute("SELECT snapshot_key,captured_at,payload_json FROM sop_snapshots"):
                batch, sep, sku = str(key).partition("::")
                if sep:
                    yield batch, sku, stamp, {"fields": _read_object(raw)}
        elif not archive and "kdocs_rows" in tables:
            for batch, sku, stamp, raw in db.execute("SELECT batch_id,sku,created_at,payload FROM kdocs_rows"):
                payload = _read_object(raw)
                stock = {k: payload[k] for k in ("库存数", "库存数量", "stock") if k in payload}
                for value in stock.values():
                    yield batch, sku, stamp, {"fields": {"stock": value}}


def find_zero_stock(archive_db: Path, team_db: Path, reports_dir: Path) -> dict[str, list[str]]:
    # Keep the newest explicit observation for each batch/SKU. Conflicting
    # measurements at the same instant never establish that total stock is zero.
    latest = {}
    latest_full_batch = {}
    latest_membership = {}
    sources = (
        (_database_rows(archive_db, archive=True), True),
        (_report_rows(reports_dir / "sop_run.json"), True),
        (_database_rows(team_db, archive=False), False),
    )
    for rows, full_report in sources:
        for batch, sku, stamp, row in rows:
            if not isinstance(batch, str) or not isinstance(sku, str):
                continue
            batch, sku = batch.strip().upper(), sku.strip().upper()
            if not batch or not sku or batch.startswith("UNASSIGNED"):
                continue
            observed = _epoch(stamp)
            key = (batch, sku)
            if full_report:
                latest_full_batch[batch] = max(latest_full_batch.get(batch, float("-inf")), observed)
            latest_membership[key] = max(latest_membership.get(key, float("-inf")), observed)
            fields = row.get("fields")
            if not isinstance(fields, dict) or "stock" not in fields:
                continue
            # "message" fields are inherited by all SKUs in a batch.
            if (row.get("field_origin") or {}).get("stock") == "message":
                continue
            value = str(fields["stock"]).strip()
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
                continue
            zero = Decimal(value) == 0
            previous = latest.get(key)
            if previous is None or observed > previous[0]:
                latest[key] = observed, zero
            elif observed == previous[0] and not zero:
                latest[key] = observed, False
    matched = defaultdict(list)
    for (batch, sku), (_, zero) in sorted(latest.items()):
        # An old export may still contain a SKU removed from the latest SOP.
        if zero and latest_membership[(batch, sku)] >= latest_full_batch.get(batch, float("-inf")):
            matched[batch].append(sku)
    return dict(matched)


def import_zero_stock(store: Store, archive_db: Path, reports_dir: Path) -> dict[str, list[str]]:
    matched = find_zero_stock(archive_db, store.db_path, reports_dir)
    registered = {}
    for batch, skus in matched.items():
        review=store.register_zero_stock(batch, skus)
        included=sorted(set(skus) & set(review.get("skus",[])))
        if included:registered[batch]=included
    return registered
