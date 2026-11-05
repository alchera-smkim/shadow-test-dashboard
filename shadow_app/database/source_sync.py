"""Read Shadow rows from MySQL, optionally through an SSH bastion."""

from __future__ import annotations

import os
import re
import socket
import subprocess
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta

from shadow_app.database.store import LocalStore
from shadow_app.contracts import DOCUMENTS


IDENTIFIER = re.compile(r"^[A-Za-z0-9_]+$")


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}


def require_identifier(value: str, name: str) -> str:
    if not IDENTIFIER.fullmatch(value):
        raise ValueError(f"{name}에는 영문, 숫자, 밑줄만 사용할 수 있습니다.")
    return value


@dataclass(frozen=True)
class SourceSettings:
    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str
    results_table: str = "ocr_ssa_shadow_results"
    customers_table: str = "customers"
    config_table: str = "ocr_ssa_shadow_configs"
    time_zone: str = "+09:00"
    initial_since: str = ""
    overlap_minutes: int = 30
    batch_size: int = 1000
    bastion_host: str = ""
    bastion_port: int = 22
    bastion_user: str = ""
    bastion_password: str = ""
    bastion_known_hosts_file: str = "/run/ssh/known_hosts"

    @classmethod
    def from_env(cls) -> "SourceSettings":
        return cls(
            db_host=os.environ.get("SOURCE_DB_HOST", ""),
            db_port=int(os.environ.get("SOURCE_DB_PORT", "3306")),
            db_name=os.environ.get("SOURCE_DB_NAME", ""),
            db_user=os.environ.get("SOURCE_DB_USER", ""),
            db_password=os.environ.get("SOURCE_DB_PASSWORD", ""),
            results_table=require_identifier(
                os.environ.get("SOURCE_RESULTS_TABLE", "ocr_ssa_shadow_results"),
                "SOURCE_RESULTS_TABLE",
            ),
            customers_table=require_identifier(
                os.environ.get("SOURCE_CUSTOMERS_TABLE", "customers"),
                "SOURCE_CUSTOMERS_TABLE",
            ),
            config_table=require_identifier(
                os.environ.get("SOURCE_CONFIG_TABLE", "ocr_ssa_shadow_configs"),
                "SOURCE_CONFIG_TABLE",
            ),
            time_zone=os.environ.get("SOURCE_DB_TIME_ZONE", "+09:00"),
            initial_since=os.environ.get("SOURCE_SYNC_SINCE", ""),
            overlap_minutes=max(0, int(os.environ.get("SYNC_OVERLAP_MINUTES", "30"))),
            batch_size=max(1, int(os.environ.get("SYNC_BATCH_SIZE", "1000"))),
            bastion_host=os.environ.get("BASTION_HOST", ""),
            bastion_port=int(os.environ.get("BASTION_PORT", "22")),
            bastion_user=os.environ.get("BASTION_USER", ""),
            bastion_password=os.environ.get("BASTION_PASSWORD", ""),
            bastion_known_hosts_file=os.environ.get(
                "BASTION_KNOWN_HOSTS_FILE", "/run/ssh/known_hosts"
            ),
        )

    def validate(self) -> None:
        missing = [name for name, value in (
            ("SOURCE_DB_HOST", self.db_host),
            ("SOURCE_DB_NAME", self.db_name),
            ("SOURCE_DB_USER", self.db_user),
            ("SOURCE_DB_PASSWORD", self.db_password),
        ) if not value]
        if missing:
            raise ValueError(f"필수 DB 설정이 없습니다: {', '.join(missing)}")
        if self.bastion_host and not self.bastion_user:
            raise ValueError("BASTION_HOST 사용 시 BASTION_USER가 필요합니다.")
        if self.bastion_host and not self.bastion_password:
            raise ValueError("BASTION_HOST 사용 시 BASTION_PASSWORD가 필요합니다.")


class SshTunnel(AbstractContextManager):
    def __init__(self, settings: SourceSettings):
        self.settings = settings
        self.process: subprocess.Popen | None = None
        self.local_port = settings.db_port

    @staticmethod
    def free_port() -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def __enter__(self) -> tuple[str, int]:
        if not self.settings.bastion_host:
            return self.settings.db_host, self.settings.db_port
        self.local_port = self.free_port()
        command = [
            "sshpass", "-e", "ssh", "-N",
            "-L", f"127.0.0.1:{self.local_port}:{self.settings.db_host}:{self.settings.db_port}",
            "-p", str(self.settings.bastion_port),
            "-o", "BatchMode=no",
            "-o", "PreferredAuthentications=password",
            "-o", "PubkeyAuthentication=no",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self.settings.bastion_known_hosts_file}",
        ]
        command.append(f"{self.settings.bastion_user}@{self.settings.bastion_host}")
        child_env = os.environ.copy()
        child_env["SSHPASS"] = self.settings.bastion_password
        self.process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, env=child_env,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                error = (self.process.stderr.read() if self.process.stderr else "").strip()
                raise ConnectionError(f"SSH 터널 시작 실패: {error or 'ssh exited'}")
            try:
                with socket.create_connection(("127.0.0.1", self.local_port), timeout=0.25):
                    return "127.0.0.1", self.local_port
            except OSError:
                time.sleep(0.1)
        self.close()
        raise TimeoutError("SSH 터널이 15초 안에 열리지 않았습니다.")

    def close(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def __exit__(self, *exc_info) -> None:
        self.close()


def sync_once(store: LocalStore, settings: SourceSettings) -> int:
    settings.validate()
    try:
        import pymysql
        from pymysql.cursors import DictCursor
    except ImportError as exc:
        raise RuntimeError("PyMySQL이 설치되어 있지 않습니다.") from exc

    state = store.get_state("source_last_created_at")
    if state:
        since = datetime.fromisoformat(state) - timedelta(minutes=settings.overlap_minutes)
    elif settings.initial_since:
        since = datetime.fromisoformat(settings.initial_since)
    else:
        raise ValueError("최초 동기화에는 SOURCE_SYNC_SINCE가 필요합니다.")

    total = 0
    newest = state
    with SshTunnel(settings) as (host, port):
        connection = pymysql.connect(
            host=host,
            port=port,
            user=settings.db_user,
            password=settings.db_password,
            database=settings.db_name,
            charset="utf8mb4",
            cursorclass=DictCursor,
            connect_timeout=10,
            read_timeout=60,
            write_timeout=30,
            autocommit=True,
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET time_zone=%s", (settings.time_zone,))
                cursor.execute("SELECT NOW(6) AS sync_until")
                until = cursor.fetchone()["sync_until"]
                # Older Shadow schemas contain neither request discriminator.
                # Select optional metadata only when the source actually stores it.
                projections = []
                for column in ("document_type", "request_path", "request_options", "provider_calls"):
                    cursor.execute(f"SHOW COLUMNS FROM `{settings.results_table}` LIKE %s", (column,))
                    found = cursor.fetchone()
                    projections.append(f"r.{column}" if found and found.get("Field") == column else f"NULL AS {column}")
                last_created = since
                last_id = ""
                while True:
                    sql = f"""
                        SELECT r.id,r.transaction_id,r.s3_image_url,r.ekyc_result,
                               r.attempt_id,r.customer_id,r.requested_operations,
                               r.shadow_result,r.error_details,r.created_at,
                               r.ekyc_provider_elapsed_ms,r.shadow_provider_elapsed_ms,
                               c.name AS customer_name, {', '.join(projections)}
                        FROM `{settings.results_table}` r
                        LEFT JOIN `{settings.customers_table}` c ON c.id=r.customer_id
                        WHERE r.created_at >= %s AND r.created_at < %s
                          AND (r.created_at > %s OR (r.created_at = %s AND r.id > %s))
                        ORDER BY r.created_at,r.id
                        LIMIT %s
                    """
                    cursor.execute(
                        sql,
                        (since, until, last_created, last_created, last_id, settings.batch_size),
                    )
                    rows = cursor.fetchall()
                    if not rows:
                        break
                    store.upsert_results(rows)
                    total += len(rows)
                    last_created = rows[-1]["created_at"]
                    last_id = rows[-1]["id"]
                    newest = last_created.isoformat(sep=" ") if isinstance(last_created, datetime) else str(last_created)
                    if len(rows) < settings.batch_size:
                        break
                cursor.execute(f"""
                    SELECT c.id AS customer_id, c.name AS customer_name,
                           COALESCE(sc.enabled, 0) AS enabled, sc.updated_at,
                           {', '.join('sc.' + column for column in DOCUMENTS)}
                    FROM `{settings.customers_table}` c
                    LEFT JOIN `{settings.config_table}` sc ON sc.customer_id = c.id
                    ORDER BY c.id
                """)
                configs = cursor.fetchall()
                store.replace_configs(configs)
        finally:
            connection.close()
    if newest:
        store.set_state("source_last_created_at", newest)
    return total
