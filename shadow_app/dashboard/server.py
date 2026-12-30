#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Serve the Shadow dashboard and decrypt its S3 images on demand."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv
except ImportError as exc:
    raise SystemExit("requirements.txt 의 패키지를 먼저 설치하세요.") from exc

from shadow_app.images.decrypt import decrypt_image  # noqa: E402
from shadow_app.dashboard.generator import read_rows, render  # noqa: E402
from shadow_app.dashboard.query import DashboardQueries, StaleSnapshot  # noqa: E402
from shadow_app.dashboard.image_store import BackupImageStore, BackupLocation, MAX_ENCRYPTED_BYTES  # noqa: E402


class DashboardRuntime:
    def __init__(
        self,
        backup_dir: Path,
        records: Iterable[dict] | None = None,
        status_provider=None,
        additional_backup_dirs: tuple[Path, ...] = (),
        *,
        index_path: Path | None = None,
    ):
        self._lock = threading.RLock()
        self._reload_lock = threading.Lock()
        self.dashboard = render([], server_mode=True).encode("utf-8")
        self._queries: DashboardQueries | None = None
        self.image_keys: dict[str, str | BackupLocation] = {}
        self.status_provider = status_provider or (lambda: {})
        self.image_store = BackupImageStore(backup_dir, set(), additional_backup_dirs, index_path=index_path)
        try:
            self.reload(records if records is not None else [])
        except BaseException:
            self.image_store.close()
            raise

    def _records_with_images(
        self, records: Iterable[dict], image_keys: dict[str, str | BackupLocation],
    ):
        for row in records:
            reference = image_keys.get(row["id"])
            if isinstance(reference, BackupLocation):
                location = reference
            elif reference:
                location = self.image_store.find_location(reference)
            else:
                location = None
            row["imageSource"] = None
            if location is not None:
                row["backupPath"] = self.image_store.location_path(location)
                member = location.member or location.container.name
                name = member.replace("\\", "/").rsplit("/", 1)[-1]
                row["imageSource"] = "id_card" if name.startswith("id_card_") else "shadow"
            elif reference:
                row["backupPath"] = self.image_store.missing_path(reference)
            row["imageAvailable"] = location is not None
            yield row

    def reload(
        self,
        records: Iterable[dict],
        image_references: dict[str, str | BackupLocation] | None = None,
    ) -> None:
        with self._reload_lock:
            if image_references is None:
                # Standalone callers supply records without a precomputed reference map.
                if not isinstance(records, (list, tuple)):
                    records = list(records)
                image_keys = {
                    row["id"]: row["s3Path"] for row in records
                    if row["s3Path"] and not row["s3Path"].startswith("id_crop/")
                }
                if set(image_keys.values()) != self.image_store.allowed_keys:
                    self.image_store.refresh(force=True)
            else:
                image_keys = image_references

            allowed_keys = {reference for reference in image_keys.values() if isinstance(reference, str)}
            queries = DashboardQueries(self._records_with_images(records, image_keys))
            try:
                with self._lock:
                    self.image_store.update_allowed_keys(allowed_keys, refresh=False)
                    previous = self._queries
                    self._queries = queries
                    self.image_keys = image_keys
            except BaseException:
                queries.close()
                raise
            # Requests hold strong references to their query snapshot until completion.
            # The previous temporary database closes when the last reference is released.
            del previous

    def image_reference(self, row_id: str) -> str | BackupLocation | None:
        with self._lock:
            return self.image_keys.get(row_id)

    def query_snapshot(self) -> DashboardQueries:
        with self._lock:
            if self._queries is None:
                raise RuntimeError("dashboard query snapshot is unavailable")
            return self._queries

    def snapshot(self) -> tuple[bytes, dict[str, str | BackupLocation]]:
        with self._lock:
            return self.dashboard, dict(self.image_keys)

    def close(self) -> None:
        with self._reload_lock:
            with self._lock:
                previous = self._queries
                self._queries = None
            del previous
            self.image_store.close()


def detect_image(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    raise ValueError("복호화 결과가 지원하는 이미지 형식이 아닙니다.")


class DashboardHandler(BaseHTTPRequestHandler):
    dashboard: bytes = b""
    image_keys: dict[str, str] = {}
    image_store: BackupImageStore
    runtime: DashboardRuntime | None = None

    def send_content_headers(self, status: int, content_type: str, length: int) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

    def send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        try:
            self.send_content_headers(status, content_type, len(body))
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # Changing a filter can cancel the previous read-only request.
            pass

    def send_dashboard(self) -> None:
        dashboard = self.runtime.dashboard if self.runtime is not None else self.dashboard
        self.send_bytes(200, "text/html; charset=utf-8", dashboard)

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_bytes(status, "application/json; charset=utf-8", body)

    def serve_dashboard_query(self, parameters: dict[str, list[str]]) -> None:
        try:
            result = self.runtime.query_snapshot().query(parameters)
        except ValueError:
            self.send_json(400, {"error": "유효하지 않은 조회 조건입니다."})
            return
        except Exception as exc:
            print(f"dashboard query failed: {type(exc).__name__}", file=sys.stderr)
            self.send_json(500, {"error": "대시보드 조회 실패"})
            return
        self.send_json(200, result)

    def serve_dashboard_detail(self, row_id: str, parameters: dict[str, list[str]]) -> None:
        generation = parameters.get("generation", [None])[0]
        try:
            body = self.runtime.query_snapshot().detail(row_id, generation)
        except StaleSnapshot:
            self.send_json(409, {"error": "데이터가 갱신되었습니다. 목록을 다시 조회해 주세요."})
            return
        except Exception as exc:
            print(f"dashboard detail failed: {type(exc).__name__}", file=sys.stderr)
            self.send_json(500, {"error": "요청 상세 조회 실패"})
            return
        if body is None:
            self.send_json(404, {"error": "요청 결과를 찾을 수 없습니다."})
            return
        self.send_bytes(200, "application/json; charset=utf-8", body)

    def log_request(self, code="-", size="-") -> None:
        if self.path.startswith("/api/dashboard"):
            # The search parameter may contain transaction or attempt identifiers.
            path = urlsplit(self.path).path
            if path.startswith("/api/dashboard/detail/"):
                path = "/api/dashboard/detail/<id>"
            self.log_message('"%s %s %s" %s %s', self.command, path, self.request_version, str(code), str(size))
        else:
            super().log_request(code, size)

    def send_error_text(self, status: int, message: str) -> None:
        self.send_bytes(status, "text/plain; charset=utf-8", message.encode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path == "/healthz":
            self.send_bytes(200, "application/json; charset=utf-8", b'{"status":"ok"}')
            return
        if parsed.path in ("/", "/index.html"):
            self.send_dashboard()
            return
        if parsed.path == "/api/status":
            status = self.runtime.status_provider() if self.runtime else {}
            body = json.dumps(status, ensure_ascii=False, default=str).encode("utf-8")
            self.send_bytes(200, "application/json; charset=utf-8", body)
            return
        if parsed.path == "/api/dashboard" and self.runtime is not None:
            self.serve_dashboard_query(parse_qs(parsed.query, keep_blank_values=True))
            return
        detail_prefix = "/api/dashboard/detail/"
        if parsed.path.startswith(detail_prefix) and self.runtime is not None:
            self.serve_dashboard_detail(unquote(parsed.path[len(detail_prefix):]), parse_qs(parsed.query))
            return
        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        prefix = "/api/images/"
        if parsed.path.startswith(prefix):
            self.serve_image(unquote(parsed.path[len(prefix):]), parse_qs(parsed.query))
            return
        self.send_error_text(404, "찾을 수 없습니다.")

    def serve_image(self, row_id: str, query: dict[str, list[str]]) -> None:
        reference = self.runtime.image_reference(row_id) if self.runtime else self.image_keys.get(row_id)
        if not reference:
            self.send_error_text(404, "이 시도의 이미지 경로를 찾을 수 없습니다.")
            return
        try:
            store = self.runtime.image_store if self.runtime else self.image_store
            if isinstance(reference, BackupLocation):
                encrypted = store.read_location(reference)
            else:
                location = store.find_location(reference) if self.runtime else store.location_for(reference)
                encrypted = store.read_location(location) if location is not None else None
            if encrypted is None:
                self.send_error_text(404, "백업 폴더에서 이미지를 찾을 수 없습니다.")
                return
            decrypted = decrypt_image(encrypted, os.environ.get("DB_HEX_SECRET_KEY", ""))
            mime, extension = detect_image(decrypted)
        except (OSError, zipfile.BadZipFile, KeyError) as exc:
            print(f"backup image read failed: row={row_id}, error={type(exc).__name__}", file=sys.stderr)
            self.send_error_text(500, "백업 이미지를 읽지 못했습니다.")
            return
        except ValueError:
            self.send_error_text(422, "이미지를 복호화하지 못했습니다.")
            return

        download = query.get("download") == ["1"]
        disposition = "attachment" if download else "inline"
        filename = f"shadow-{row_id}{extension}"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(decrypted)))
        self.send_header("Content-Disposition", f'{disposition}; filename="{filename}"')
        self.send_header("Cache-Control", "no-store, private")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(decrypted)


def create_server(
    host: str,
    port: int,
    runtime: DashboardRuntime,
) -> ThreadingHTTPServer:
    class BoundDashboardHandler(DashboardHandler):
        pass

    BoundDashboardHandler.runtime = runtime
    return ThreadingHTTPServer((host, port), BoundDashboardHandler)


def main() -> None:
    load_dotenv(ROOT / ".env", override=False, interpolate=False)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path, help="12-column CSV export")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=Path(os.environ.get("SHADOW_BACKUP_DIR", "/home/ec2-user/s3_image_download/download/")),
        help="images/backup.py가 ZIP 또는 날짜 폴더를 저장하는 경로",
    )
    args = parser.parse_args()

    records = read_rows(args.input)
    runtime = DashboardRuntime(args.backup_dir, records)
    server = create_server(args.host, args.port, runtime)
    print(f"Shadow dashboard: http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    finally:
        server.server_close()
        runtime.close()


if __name__ == "__main__":
    main()
