"""Persistent local SQLite store for synchronized Shadow results."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Mapping

from shadow_app.responses import fill_missing_names, set_ssa_fields, fill_missing_ocr
from shadow_app.contracts import DOCUMENTS


RESULT_COLUMNS = (
    "id", "transaction_id", "s3_image_url", "ekyc_result", "attempt_id",
    "customer_id", "requested_operations", "shadow_result", "error_details",
    "created_at", "ekyc_provider_elapsed_ms", "shadow_provider_elapsed_ms",
    "customer_name", "document_type", "request_path", "request_options", "provider_calls",
)


class LocalStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def initialize(self) -> None:
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS shadow_results (
                    id TEXT PRIMARY KEY,
                    transaction_id TEXT NOT NULL,
                    s3_image_url TEXT,
                    ekyc_result TEXT,
                    attempt_id TEXT,
                    customer_id TEXT,
                    requested_operations TEXT,
                    shadow_result TEXT,
                    error_details TEXT,
                    created_at TEXT NOT NULL,
                    ekyc_provider_elapsed_ms INTEGER,
                    shadow_provider_elapsed_ms INTEGER,
                    customer_name TEXT,
                    local_image_path TEXT,
                    synced_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_shadow_created
                    ON shadow_results(created_at, id);
                CREATE INDEX IF NOT EXISTS idx_shadow_transaction_attempt
                    ON shadow_results(transaction_id, attempt_id);
                CREATE INDEX IF NOT EXISTS idx_shadow_customer
                    ON shadow_results(customer_id);
                CREATE TABLE IF NOT EXISTS sync_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ssa_backfills (
                    id TEXT PRIMARY KEY,
                    quram TEXT NOT NULL,
                    shadow TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ssa_backfill_attempts (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    row_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    http_status INTEGER,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ssa_attempt_row
                    ON ssa_backfill_attempts(row_id, sequence);
                CREATE TABLE IF NOT EXISTS shadow_name_backfills (
                    id TEXT PRIMARY KEY,
                    transaction_id TEXT NOT NULL,
                    attempt_id TEXT,
                    names_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS job_runs (
                    job_name TEXT PRIMARY KEY,
                    started_at TEXT,
                    completed_at TEXT,
                    last_success_at TEXT,
                    status TEXT NOT NULL,
                    message TEXT
                );
                CREATE TABLE IF NOT EXISTS shadow_configs (
                    customer_id TEXT PRIMARY KEY,
                    customer_name TEXT,
                    enabled INTEGER NOT NULL,
                    updated_at TEXT,
                    synced_at TEXT NOT NULL
                );
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(job_runs)")}
            if "last_success_at" not in columns:
                db.execute("ALTER TABLE job_runs ADD COLUMN last_success_at TEXT")
            config_columns = {row[1] for row in db.execute("PRAGMA table_info(shadow_configs)")}
            for column in DOCUMENTS:
                if column not in config_columns:
                    db.execute(f"ALTER TABLE shadow_configs ADD COLUMN {column} INTEGER")
            result_columns = {row[1] for row in db.execute("PRAGMA table_info(shadow_results)")}
            for column in ("document_type", "request_path", "request_options", "provider_calls"):
                if column not in result_columns:
                    db.execute(f"ALTER TABLE shadow_results ADD COLUMN {column} TEXT")
            if "local_image_path" not in result_columns:
                db.execute("ALTER TABLE shadow_results ADD COLUMN local_image_path TEXT")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_shadow_local_image "
                "ON shadow_results(local_image_path)"
            )

    @staticmethod
    def _text(value) -> str | None:
        if value is None:
            return None
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if isinstance(value, datetime):
            return value.isoformat(sep=" ")
        return str(value)

    def upsert_results(self, rows: Iterable[Mapping]) -> int:
        now = datetime.now(timezone.utc).isoformat()
        values = []
        for row in rows:
            item = [self._text(row.get(column)) for column in RESULT_COLUMNS]
            item.extend([now])
            values.append(item)
        if not values:
            return 0
        placeholders = ",".join("?" for _ in range(len(RESULT_COLUMNS) + 1))
        updates = ",".join(
            f"{column}=excluded.{column}" for column in RESULT_COLUMNS if column != "id"
        ) + ",synced_at=excluded.synced_at"
        with self.connect() as db:
            # Serialize source refreshes with local backfill writes.
            db.execute("BEGIN IMMEDIATE")
            for item in values:
                existing = db.execute(
                    "SELECT ekyc_result,shadow_result,request_path,request_options,provider_calls FROM shadow_results WHERE id=? AND transaction_id IS ? AND attempt_id IS ?",
                    (item[0], item[RESULT_COLUMNS.index("transaction_id")], item[RESULT_COLUMNS.index("attempt_id")]),
                ).fetchone()
                if existing is not None:
                    # Keep a verified historical route when older source rows
                    # have no path. A real source value still takes precedence.
                    path_index = RESULT_COLUMNS.index("request_path")
                    if not (item[path_index] or "").strip():
                        item[path_index] = existing["request_path"]
                    for column in ("request_options", "provider_calls"):
                        index = RESULT_COLUMNS.index(column)
                        if item[index] in (None, "", "null"):
                            item[index] = existing[column]
                    for column, previous in zip(("ekyc_result", "shadow_result"), existing):
                        index = RESULT_COLUMNS.index(column)
                        try:
                            incoming = json.loads(item[index]) if item[index] else {}
                            saved = json.loads(previous) if previous else {}
                        except (TypeError, ValueError):
                            continue
                        if isinstance(incoming, dict) and isinstance(saved, dict) and fill_missing_ocr(incoming, saved):
                            item[index] = json.dumps(incoming, ensure_ascii=False, separators=(",", ":"))
                override = db.execute(
                    "SELECT quram,shadow FROM ssa_backfills WHERE id=?", (item[0],)
                ).fetchone()
                for column, pair in zip(("ekyc_result", "shadow_result"), override or ()):
                    decoded_pair = json.loads(pair)
                    if decoded_pair is None:
                        continue
                    index = RESULT_COLUMNS.index(column)
                    result = json.loads(item[index]) if item[index] else {}
                    if not isinstance(result, dict):
                        raise ValueError(f"{column} must be a JSON object")
                    set_ssa_fields(result, *decoded_pair)
                    item[index] = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                names = db.execute(
                    "SELECT names_json FROM shadow_name_backfills "
                    "WHERE id=? AND transaction_id=? AND attempt_id IS ?",
                    (item[0], item[RESULT_COLUMNS.index("transaction_id")],
                     item[RESULT_COLUMNS.index("attempt_id")]),
                ).fetchone()
                if names is not None:
                    index = RESULT_COLUMNS.index("shadow_result")
                    try:
                        result = json.loads(item[index])
                    except (TypeError, ValueError):
                        result = None
                    if isinstance(result, dict) and fill_missing_names(result, json.loads(names[0])):
                        item[index] = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            db.executemany(
                f"INSERT INTO shadow_results ({','.join(RESULT_COLUMNS)},synced_at) "
                f"VALUES ({placeholders}) ON CONFLICT(id) DO UPDATE SET {updates}",
                values,
            )
        return len(values)

    def iter_results(self, with_images_only: bool = False) -> Iterator[dict]:
        where = " WHERE local_image_path IS NOT NULL" if with_images_only else ""
        with closing(self.connect()) as db:
            db.execute("PRAGMA temp_store=FILE")
            for row in db.execute(
                f"SELECT {','.join(RESULT_COLUMNS)},local_image_path "
                f"FROM shadow_results{where} ORDER BY created_at,id"
            ):
                yield dict(row)

    def list_results(self, with_images_only: bool = False) -> list[dict]:
        return list(self.iter_results(with_images_only))

    def iter_image_candidates(self) -> Iterator[dict]:
        """Read image identifiers and transaction cardinality without loading OCR responses."""
        with closing(self.connect()) as db:
            db.execute("PRAGMA temp_store=FILE")
            for row in db.execute("""
                SELECT id, s3_image_url, transaction_id, attempt_id, customer_id,
                       COUNT(*) OVER (
                           PARTITION BY COALESCE(NULLIF(customer_id, ''), '미상'),
                                        COALESCE(transaction_id, '')
                       ) AS transaction_count
                FROM shadow_results
                ORDER BY created_at, id
            """):
                yield dict(row)

    def replace_image_paths(self, paths_by_id: Mapping[str, str]) -> int:
        """Replace the complete local-image association snapshot atomically."""
        values = (
            (self._text(row_id), self._text(path))
            for row_id, path in paths_by_id.items()
            if row_id and path
        )
        with closing(self.connect()) as db, db:
            # Stage the replacement on disk before taking the main DB write lock.
            db.execute("PRAGMA temp_store=FILE")
            db.execute("""
                CREATE TEMP TABLE image_paths (
                    id TEXT PRIMARY KEY,
                    path TEXT NOT NULL
                ) WITHOUT ROWID
            """)
            db.executemany(
                "INSERT INTO image_paths(id,path) VALUES(?,?) "
                "ON CONFLICT(id) DO UPDATE SET path=excluded.path",
                values,
            )
            db.commit()

            # Keep existing links in place unless the new snapshot differs.
            # Both updates commit together, including links to removed files.
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                UPDATE shadow_results SET local_image_path=image_paths.path
                FROM image_paths
                WHERE shadow_results.id=image_paths.id
                  AND shadow_results.local_image_path IS NOT image_paths.path
            """)
            db.execute("""
                UPDATE shadow_results SET local_image_path=NULL
                WHERE local_image_path IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM image_paths WHERE image_paths.id=shadow_results.id
                )
            """)
        return sum(1 for row_id, path in paths_by_id.items() if row_id and path)

    def count_results(self) -> int:
        with self.connect() as db:
            return int(db.execute("SELECT COUNT(*) FROM shadow_results").fetchone()[0])

    def count_results_with_images(self) -> int:
        with self.connect() as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM shadow_results WHERE local_image_path IS NOT NULL"
            ).fetchone()[0])

    def replace_configs(self, rows: Iterable[Mapping]) -> int:
        """Publish one complete customer/config snapshot after a successful source query."""
        now = datetime.now(timezone.utc).isoformat()
        values = [
            (
                self._text(row.get("customer_id")),
                self._text(row.get("customer_name")),
                int(bool(row.get("enabled"))),
                self._text(row.get("updated_at")),
                now,
                *(row.get(column) for column in DOCUMENTS),
            )
            for row in rows
        ]
        with self.connect() as db:
            db.execute("DELETE FROM shadow_configs")
            db.executemany(
                "INSERT INTO shadow_configs(customer_id,customer_name,enabled,updated_at,synced_at,"
                + ','.join(DOCUMENTS) + ") VALUES(" + ','.join('?' for _ in range(5 + len(DOCUMENTS))) + ")",
                values,
            )
            db.execute(
                "INSERT INTO sync_state(key,value,updated_at) VALUES('configs_synced_at',?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (now, now),
            )
        return len(values)

    def list_configs(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT customer_id,customer_name,enabled,updated_at," + ','.join(DOCUMENTS) + " "
                "FROM shadow_configs ORDER BY enabled DESC, CAST(customer_id AS INTEGER)"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_state(self, key: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_state(self, key: str, value: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.connect() as db:
            db.execute(
                "INSERT INTO sync_state(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (key, value, now),
            )

    def start_job(self, name: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.connect() as db:
            db.execute(
                "INSERT INTO job_runs(job_name,started_at,status,message) VALUES(?,?,'running',NULL) "
                "ON CONFLICT(job_name) DO UPDATE SET started_at=excluded.started_at,status='running',message=NULL",
                (name, now),
            )

    def finish_job(self, name: str, status: str, message: str = "") -> None:
        now = datetime.now(timezone.utc).isoformat()
        last_success_at = now if status == "success" else None
        with self.connect() as db:
            db.execute(
                "INSERT INTO job_runs(job_name,completed_at,last_success_at,status,message) "
                "VALUES(?,?,?,?,?) "
                "ON CONFLICT(job_name) DO UPDATE SET completed_at=excluded.completed_at,"
                "last_success_at=CASE WHEN excluded.status='success' THEN excluded.completed_at "
                "ELSE job_runs.last_success_at END,status=excluded.status,message=excluded.message",
                (name, now, last_success_at, status, message[:2000]),
            )

    def status(self) -> dict:
        with self.connect() as db:
            jobs = [dict(row) for row in db.execute(
                "SELECT job_name,started_at,completed_at,last_success_at,status,message "
                "FROM job_runs ORDER BY job_name"
            )]
            count = int(db.execute(
                "SELECT COUNT(*) FROM shadow_results WHERE local_image_path IS NOT NULL"
            ).fetchone()[0])
            newest = db.execute(
                "SELECT MAX(created_at) FROM shadow_results WHERE local_image_path IS NOT NULL"
            ).fetchone()[0]
            configs = [dict(row) for row in db.execute(
                "SELECT customer_id,customer_name,enabled,updated_at," + ','.join(DOCUMENTS) + " "
                "FROM shadow_configs ORDER BY enabled DESC, CAST(customer_id AS INTEGER)"
            )]
            state = db.execute(
                "SELECT value FROM sync_state WHERE key='configs_synced_at'"
            ).fetchone()
        return {
            "records": count,
            "newest_created_at": newest,
            "jobs": jobs,
            "configs": configs,
            "configs_synced_at": state[0] if state else None,
        }
