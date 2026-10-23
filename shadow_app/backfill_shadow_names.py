"""One-off Shadow name repair in local SQLite; default mode only lists candidates."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sqlite3
import time
import uuid
import zipfile
from datetime import datetime, timezone
from dataclasses import replace
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from shadow_app.backfill_ssa import (
    ROOT, ProviderRequestError, ProviderSettings, audit_write, image_filename,
    read_encrypted_locator,
)
from shadow_app.database.store import LocalStore
from shadow_app.contracts import overseas_backfill_allowed
from shadow_app.images.decrypt import decrypt_image
from shadow_app.responses import fill_missing_names, response_names, response_state


LOG = logging.getLogger("shadow_app.backfill_shadow_names")
IDENTITY_FIELDS = ("transaction_id", "attempt_id", "s3_image_url")


def missing_shadow_name(value: Any) -> bool:
    try:
        result = json.loads(value) if isinstance(value, (str, bytes)) else value
    except (ValueError, UnicodeError):
        return False
    return (isinstance(result, dict) and response_state(result) == "success"
            and not response_names(result))


class ShadowNameProvider(ProviderSettings):
    missing_fields_error = "missing_name_fields"

    def extract_fields(self, payload: Any) -> dict[str, str]:
        if not isinstance(payload, dict) or response_state(payload) != "success":
            raise ValueError("Shadow response is not a confirmed OCR success")
        names = response_names(payload)
        if not names:
            raise ValueError("Shadow response has no populated name")
        return names

    def success_metadata(self, fields: dict[str, str]) -> dict:
        # The HTTP/audit layer must never include the name values.
        return {"name_fields": sorted(fields)}


def shadow_provider() -> ShadowNameProvider:
    provider = ShadowNameProvider.from_env("SHADOW_SSA", "Shadow OCR name backfill")
    return replace(provider, form={**provider.form, "ssa_mode": False})


def load_candidates(
    path: Path, customer_ids: tuple[str, ...] = (), since: str = "", until: str = "",
    limit: int | None = None, row_id: str | None = None,
) -> list[dict]:
    filters = ["local_image_path IS NOT NULL", "TRIM(local_image_path) <> ''"]
    parameters: list[Any] = []
    if row_id is not None:
        filters.append("id = ?")
        parameters.append(row_id)
    if customer_ids:
        filters.append(f"customer_id IN ({','.join('?' for _ in customer_ids)})")
        parameters.extend(customer_ids)
    if since:
        filters.append("created_at >= ?")
        parameters.append(since)
    if until:
        filters.append("created_at < ?")
        parameters.append(until)
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        candidates = []
        for row in connection.execute(
            "SELECT id,transaction_id,attempt_id,s3_image_url,customer_id,created_at,"
            "requested_operations,ekyc_result,shadow_result,local_image_path FROM shadow_results WHERE "
            + " AND ".join(filters) + " ORDER BY created_at,id", parameters,
        ):
            if (overseas_backfill_allowed(dict(row), "name", os.environ.get("SHADOW_BACKFILL_LEGACY_UNTIL", ""))
                    and missing_shadow_name(row["shadow_result"])):
                candidates.append(dict(row))
                if limit is not None and len(candidates) >= limit:
                    break
        return candidates
    finally:
        connection.close()


def current_candidate(path: Path, selected: dict) -> dict | None:
    rows = load_candidates(path, row_id=str(selected["id"]))
    if not rows or any(rows[0][key] != selected[key] for key in IDENTITY_FIELDS):
        return None
    return rows[0]


def save_names(store: LocalStore, row: dict, names: dict[str, str]) -> bool:
    """Recheck the current row and atomically save names and the sync override."""
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute(
            "SELECT transaction_id,attempt_id,s3_image_url,shadow_result,ekyc_result,requested_operations,created_at "
            "FROM shadow_results WHERE id=?", (row["id"],),
        ).fetchone()
        if current is None or any(current[key] != row[key] for key in IDENTITY_FIELDS):
            return False
        if not overseas_backfill_allowed(dict(current), "name", os.environ.get("SHADOW_BACKFILL_LEGACY_UNTIL", "")):
            return False
        if not missing_shadow_name(current["shadow_result"]):
            return False
        result = json.loads(current["shadow_result"])
        if not fill_missing_names(result, names):
            return False
        connection.execute(
            "UPDATE shadow_results SET shadow_result=? WHERE id=?",
            (json.dumps(result, ensure_ascii=False, separators=(",", ":")), row["id"]),
        )
        connection.execute(
            "INSERT INTO shadow_name_backfills(id,transaction_id,attempt_id,names_json,updated_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "transaction_id=excluded.transaction_id,attempt_id=excluded.attempt_id,"
            "names_json=excluded.names_json,updated_at=excluded.updated_at",
            (row["id"], row["transaction_id"], row["attempt_id"],
             json.dumps(response_names(result), ensure_ascii=False),
             datetime.now(timezone.utc).isoformat()),
        )
        connection.commit()
        return True
    finally:
        connection.close()


def process_row(store: LocalStore, selected: dict, provider: ShadowNameProvider,
                audit, run_id: str, max_bytes: int) -> str:
    row = current_candidate(store.path, selected)
    if row is None:
        return "skipped_changed"
    try:
        encrypted = read_encrypted_locator(row["local_image_path"], max_bytes)
        image = decrypt_image(encrypted, os.environ.get("DB_HEX_SECRET_KEY", ""))
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        audit_write(audit, run_id=run_id, id=row["id"], status="failed",
                    error_type="image_error", exception_type=type(exc).__name__)
        return "failed"

    def record(event):
        # Exclude raw responses/messages even if an upstream error echoes a name.
        safe_keys = ("attempt", "stage", "status", "http_status", "response_received",
                     "error_type", "exception_type", "elapsed_ms", "will_retry", "name_fields")
        audit_write(audit, run_id=run_id, id=row["id"], provider="shadow",
                    **{key: event[key] for key in safe_keys if key in event})

    try:
        names = provider.request(image, image_filename(str(row["id"]), image), row, record)
    except ProviderRequestError:
        return "failed"
    # Database errors stop the run; do not repeat a successful HTTP request here.
    return "saved" if save_names(store, row, names) else "skipped_changed"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", default=str(ROOT / ".env"))
    parser.add_argument("--local-db", default="")
    parser.add_argument("--id", dest="row_id")
    parser.add_argument("--customer-id", action="append", default=[])
    parser.add_argument("--since", default="", help="inclusive created_at lower bound")
    parser.add_argument("--until", default="", help="exclusive created_at upper bound")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--apply", action="store_true", help="call Shadow and save missing names")
    parser.add_argument("--delay", type=float, default=0.2, help="seconds between rows")
    parser.add_argument("--audit-file", default="")
    parser.add_argument("--max-image-mib", type=int, default=20)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if not math.isfinite(args.delay) or args.delay < 0 or args.max_image_mib < 1:
        parser.error("--delay must be finite and nonnegative; --max-image-mib must be positive")
    load_dotenv(args.env_file, override=False, interpolate=False)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    data_dir = Path(os.environ.get("APP_DATA_DIR", os.environ.get("DATA_DIR", "./data")))
    path = Path(args.local_db or os.environ.get("LOCAL_DB_PATH", data_dir / "shadow.db"))
    if not path.is_file():
        parser.error(f"local database not found: {path}")
    customers = tuple(part.strip() for value in args.customer_id
                      for part in value.split(",") if part.strip())
    rows = load_candidates(path, customers, args.since, args.until, args.limit, args.row_id)
    print(json.dumps({"mode": "apply" if args.apply else "list_only", "candidates": len(rows),
                      "ids": [row["id"] for row in rows]}, ensure_ascii=False))
    if not args.apply or not rows:
        return 0
    provider = shadow_provider()
    provider.validate()
    store = LocalStore(path)
    run_id = uuid.uuid4().hex
    audit_path = Path(args.audit_file) if args.audit_file else data_dir / "logs" / f"shadow_name_backfill_{run_id}.jsonl"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    counts = {"saved": 0, "failed": 0, "skipped_changed": 0}
    with audit_path.open("a", encoding="utf-8") as audit:
        for index, row in enumerate(rows, 1):
            status = process_row(store, row, provider, audit, run_id, args.max_image_mib * 1024 * 1024)
            counts[status] += 1
            audit_write(audit, run_id=run_id, id=row["id"], status="row_summary", result=status)
            LOG.info("[%d/%d] id=%s %s", index, len(rows), row["id"], status)
            if index < len(rows) and args.delay:
                time.sleep(args.delay)
    print(json.dumps({**counts, "audit_file": str(audit_path)}, ensure_ascii=False))
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
