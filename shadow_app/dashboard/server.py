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
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv
except ImportError as exc:
    raise SystemExit("requirements.txt 의 패키지를 먼저 설치하세요.") from exc

from shadow_app.images.decrypt import decrypt_image  # noqa: E402
from shadow_app.dashboard.generator import (  # noqa: E402
    backup_member_for_s3_key,
    backup_members_for_s3_key,
    read_rows,
    render,
)


MAX_ENCRYPTED_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class BackupLocation:
    container: Path
    member: str | None = None


class BackupImageStore:
    """Find encrypted S3 objects inside backup ZIPs or no-archive folders."""

    def __init__(
        self,
        backup_dir: Path,
        allowed_keys: set[str],
        additional_dirs: tuple[Path, ...] = (),
    ):
        self.backup_dir = backup_dir.resolve()
        self.backup_dirs = tuple(dict.fromkeys(
            path.resolve() for path in (backup_dir, *additional_dirs)
        ))
        self.allowed_keys = allowed_keys
        self._locations: dict[str, BackupLocation] = {}
        self._crop_locations: dict[tuple[str, str], tuple[BackupLocation, ...]] = {}
        self._lock = threading.Lock()
        self.refresh(force=True)

    @staticmethod
    def backup_member_for(key: str) -> str | None:
        return backup_member_for_s3_key(key)

    def display_path(self, key: str) -> str:
        with self._lock:
            location = self._locations.get(key)
        if location is not None:
            if location.member is not None:
                return f"{location.container} :: {location.member}"
            return str(location.container)
        member = self.backup_member_for(key)
        if member is None:
            return "백업 경로 확인 불가"
        return f"{self.backup_dir}/{{백업 ZIP 또는 날짜 폴더}}/{member} (현재 미발견)"

    def matched_path(self, key: str) -> str | None:
        """Return the concrete local file/ZIP member locator when the object exists."""
        with self._lock:
            location = self._locations.get(key)
        if location is None:
            return None
        if location.member is None:
            return str(location.container)
        return f"{location.container} :: {location.member}"

    @staticmethod
    def location_path(location: BackupLocation) -> str:
        if location.member is None:
            return str(location.container)
        return f"{location.container} :: {location.member}"

    @staticmethod
    def crop_identity(member: str) -> tuple[str, str, str] | None:
        """Return customer, transaction and object name for an id_crop backup member."""
        base = member.replace("\\", "/").rsplit("/", 1)[-1]
        if not base.startswith("id_crop_") or not base.endswith(".enc"):
            return None
        object_base = base[len("id_crop_"):-len(".enc")]
        parts = object_base.split("_")
        if len(parts) < 4 or not parts[0].isdigit():
            return None
        return parts[0], parts[2], base

    def unique_crop_location(self, customer_id: str, transaction_id: str) -> BackupLocation | None:
        """Return a crop only when the transaction has one unambiguous crop object."""
        with self._lock:
            locations = self._crop_locations.get((str(customer_id), str(transaction_id)), ())
        return locations[0] if len(locations) == 1 else None

    def location_for(self, key: str) -> BackupLocation | None:
        with self._lock:
            return self._locations.get(key)

    def refresh(self, force: bool = False) -> None:
        if not force:
            return
        with self._lock:
            expected = {
                member: key
                for key in self.allowed_keys
                for member in backup_members_for_s3_key(key)
            }
            found: dict[str, BackupLocation] = {}
            crop_found: dict[tuple[str, str], dict[str, BackupLocation]] = {}
            for backup_dir in self.backup_dirs:
                if not backup_dir.is_dir():
                    continue
                # Legacy backups may have been moved under a dated/run folder.
                for archive in sorted(backup_dir.rglob("*.zip"), reverse=True):
                    try:
                        with zipfile.ZipFile(archive) as zf:
                            for member in zf.namelist():
                                normalized_member = member.replace("\\", "/").strip("/")
                                crop = self.crop_identity(normalized_member)
                                if crop is not None:
                                    customer_id, transaction_id, object_name = crop
                                    crop_found.setdefault((customer_id, transaction_id), {}).setdefault(
                                        object_name, BackupLocation(archive, member)
                                    )
                                key = expected.get(normalized_member)
                                if key is None:
                                    # Some extracted/repacked legacy ZIPs contain an
                                    # extra wrapper directory. The meaningful backup
                                    # path is always the final customer/transaction/file
                                    # (or customer/unknown/file) triplet.
                                    parts = normalized_member.split("/")
                                    if len(parts) >= 3:
                                        key = expected.get("/".join(parts[-3:]))
                                if key and key not in found:
                                    found[key] = BackupLocation(archive, member)
                    except zipfile.BadZipFile:
                        print(f"backup index skipped unreadable zip: {archive.name}", file=sys.stderr)

                for encrypted_file in backup_dir.rglob("*.enc"):
                    try:
                        relative = encrypted_file.resolve().relative_to(backup_dir)
                    except ValueError:
                        continue
                    if len(relative.parts) < 3:
                        continue
                    member = "/".join(relative.parts[-3:])
                    crop = self.crop_identity(member)
                    if crop is not None:
                        customer_id, transaction_id, object_name = crop
                        crop_found.setdefault((customer_id, transaction_id), {}).setdefault(
                            object_name, BackupLocation(encrypted_file)
                        )
                    key = expected.get(member)
                    if key and key not in found:
                        found[key] = BackupLocation(encrypted_file)
            self._locations = found
            self._crop_locations = {
                identity: tuple(objects.values())
                for identity, objects in crop_found.items()
            }
            print(
                f"backup image index: {len(found)}/{len(self.allowed_keys)} objects in "
                f"{', '.join(map(str, self.backup_dirs))}",
                file=sys.stderr,
            )

    def update_allowed_keys(self, allowed_keys: set[str]) -> None:
        with self._lock:
            changed = allowed_keys != self.allowed_keys
            self.allowed_keys = allowed_keys
        if changed:
            self.refresh(force=True)

    def read(self, key: str) -> bytes | None:
        with self._lock:
            location = self._locations.get(key)
        if location is None:
            return None
        return self.read_location(location)

    def read_location(self, location: BackupLocation) -> bytes:
        if location.member is None:
            if location.container.stat().st_size > MAX_ENCRYPTED_BYTES:
                raise ValueError("암호화 이미지가 허용 크기를 초과했습니다.")
            return location.container.read_bytes()
        with zipfile.ZipFile(location.container) as zf:
            info = zf.getinfo(location.member)
            if info.file_size > MAX_ENCRYPTED_BYTES:
                raise ValueError("암호화 이미지가 허용 크기를 초과했습니다.")
            return zf.read(location.member)

    def contains(self, key: str) -> bool:
        with self._lock:
            return key in self._locations


class DashboardRuntime:
    def __init__(
        self,
        backup_dir: Path,
        records: list[dict] | None = None,
        status_provider=None,
        additional_backup_dirs: tuple[Path, ...] = (),
    ):
        self._lock = threading.RLock()
        self.dashboard = b""
        self.image_keys: dict[str, str] = {}
        self.status_provider = status_provider or (lambda: {})
        self.image_store = BackupImageStore(backup_dir, set(), additional_backup_dirs)
        self.reload(records or [])

    def reload(
        self,
        records: list[dict],
        image_references: dict[str, str | BackupLocation] | None = None,
    ) -> None:
        image_keys = image_references or {
            row["id"]: row["s3Path"] for row in records if row["s3Path"]
        }
        self.image_store.update_allowed_keys({
            reference for reference in image_keys.values()
            if isinstance(reference, str)
        })
        for row in records:
            reference = image_keys.get(row["id"])
            if isinstance(reference, BackupLocation):
                row["backupPath"] = self.image_store.location_path(reference)
                row["imageAvailable"] = True
            elif reference:
                row["backupPath"] = self.image_store.display_path(reference)
                row["imageAvailable"] = self.image_store.contains(reference)
            else:
                row["imageAvailable"] = False
        dashboard = render(records).encode("utf-8")
        with self._lock:
            self.image_keys = image_keys
            self.dashboard = dashboard

    def snapshot(self) -> tuple[bytes, dict[str, str | BackupLocation]]:
        with self._lock:
            return self.dashboard, dict(self.image_keys)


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

    def send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_error_text(self, status: int, message: str) -> None:
        self.send_bytes(status, "text/plain; charset=utf-8", message.encode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path == "/healthz":
            self.send_bytes(200, "application/json; charset=utf-8", b'{"status":"ok"}')
            return
        if parsed.path in ("/", "/index.html"):
            dashboard = self.runtime.snapshot()[0] if self.runtime else self.dashboard
            self.send_bytes(200, "text/html; charset=utf-8", dashboard)
            return
        if parsed.path == "/api/status":
            status = self.runtime.status_provider() if self.runtime else {}
            body = json.dumps(status, ensure_ascii=False, default=str).encode("utf-8")
            self.send_bytes(200, "application/json; charset=utf-8", body)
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
        image_keys = self.runtime.snapshot()[1] if self.runtime else self.image_keys
        reference = image_keys.get(row_id)
        if not reference:
            self.send_error_text(404, "이 시도의 이미지 경로를 찾을 수 없습니다.")
            return
        try:
            store = self.runtime.image_store if self.runtime else self.image_store
            encrypted = (
                store.read_location(reference)
                if isinstance(reference, BackupLocation)
                else store.read(reference)
            )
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
    server.serve_forever()


if __name__ == "__main__":
    main()
