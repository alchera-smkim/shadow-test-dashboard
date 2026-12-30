"""Run database sync, Shadow image backup, and the dashboard in one process."""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import subprocess
import sys
import threading
from datetime import date
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

from shadow_app.dashboard.generator import as_text, iter_records_from_rows, shadow_image_matches_result
from shadow_app.dashboard.server import BackupLocation, DashboardRuntime, create_server
from shadow_app.database.source_sync import SourceSettings, env_bool, sync_once
from shadow_app.database.store import LocalStore


ROOT = Path(__file__).resolve().parents[1]
LOG = logging.getLogger("shadow_app")


class RefreshLock:
    """Serialize integrated refreshes across threads and processes sharing the local database."""

    def __init__(self, database_path: Path):
        database_path = database_path.resolve()
        self.path = database_path.with_name(database_path.name + ".refresh.lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._file = None

    def __enter__(self):
        self._thread_lock.acquire()
        try:
            if self._depth == 0:
                lock_file = self.path.open("a")
                try:
                    try:
                        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        LOG.info("다른 초기화 또는 동기화 작업이 완료되기를 기다립니다.")
                        fcntl.flock(lock_file, fcntl.LOCK_EX)
                except BaseException:
                    lock_file.close()
                    raise
                self._file = lock_file
            self._depth += 1
            return self
        except BaseException:
            self._thread_lock.release()
            raise

    def __exit__(self, *_exc_info) -> None:
        try:
            self._depth -= 1
            if self._depth == 0:
                lock_file = self._file
                self._file = None
                lock_file.close()
        finally:
            self._thread_lock.release()


class IntegratedApp:
    def __init__(self, *, reconcile_on_start: bool = True):
        data_dir = Path(os.environ.get("APP_DATA_DIR", "/data"))
        database_path = Path(os.environ.get("LOCAL_DB_PATH", data_dir / "shadow.db"))
        self.backup_dir = Path(os.environ.get("SHADOW_BACKUP_DIR", data_dir / "images"))
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.legacy_backup_dirs = tuple(
            Path(value.strip())
            for value in os.environ.get("SHADOW_LEGACY_BACKUP_DIRS", "").split(",")
            if value.strip()
        )
        self._refresh_lock = RefreshLock(database_path)
        with self._refresh_lock:
            self.store = LocalStore(database_path)
            self.import_csv_if_empty()
            self.runtime = DashboardRuntime(
                self.backup_dir,
                [],
                self.store.status,
                self.legacy_backup_dirs,
                index_path=data_dir / "image-index.sqlite3",
            )
            if reconcile_on_start:
                try:
                    self.reconcile_images_and_reload(refresh_index=False)
                except BaseException:
                    self.runtime.close()
                    raise

    def import_csv_if_empty(self) -> None:
        path = os.environ.get("IMPORT_CSV_IF_EMPTY", "").strip()
        if not path or self.store.count_results():
            return
        records_path = Path(path)
        if not records_path.is_file():
            LOG.warning("초기 CSV를 찾지 못했습니다: %s", records_path)
            return
        # CSV 변환 결과가 아니라 원본 컬럼을 보존해야 하므로 DictReader로 다시 읽는다.
        import csv
        with records_path.open(newline="", encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        self.store.upsert_results(rows)
        LOG.info("초기 CSV %d행을 SQLite에 적재했습니다.", len(rows))

    def reconcile_images_and_reload(self, *, refresh_index: bool = True) -> int:
        """Persist current local-image links and publish all result rows."""
        with self._refresh_lock:
            image_store = self.runtime.image_store
            if refresh_index:
                image_store.refresh(force=True)
            image_references: dict[str, str | BackupLocation] = {}
            matched: dict[str, str] = {}
            id_card_matches = 0
            total = 0
            for row in self.store.iter_image_candidates():
                total += 1
                row_id = as_text(row["id"])
                transaction = as_text(row["transaction_id"])
                attempt = as_text(row["attempt_id"])
                key = as_text(row["s3_image_url"])
                location = None
                if key and shadow_image_matches_result(key, transaction, attempt):
                    location = image_store.find_location(key)
                if location is not None:
                    image_references[row_id] = key
                    matched[row_id] = image_store.location_path(location)
                elif row["transaction_count"] == 1:
                    customer = as_text(row["customer_id"]) or "미상"
                    id_card = image_store.unique_id_card_location(customer, transaction)
                    if id_card is not None:
                        # A submitted ID is a display fallback; only the Shadow input is usable for replay.
                        image_references[row_id] = id_card
                        id_card_matches += 1

            matched_count = len(matched)
            self.store.replace_image_paths(matched)
            del matched
            self.runtime.reload(
                iter_records_from_rows(self.store.iter_results()),
                image_references,
            )
            LOG.info(
                "Shadow 이미지 연결 완료: %d/%d건 (id_card 표시 %d건)",
                matched_count, total, id_card_matches,
            )
            return matched_count

    def sync_database(self, *, reconcile: bool = True) -> bool:
        name = "database_sync"
        self.store.start_job(name)
        try:
            count = sync_once(self.store, SourceSettings.from_env())
            linked = self.reconcile_images_and_reload() if reconcile else None
            message = (
                f"source rows processed: {count}, local rows: {self.store.count_results()}"
            )
            if linked is not None:
                message += f", rows with images: {linked}"
            self.store.finish_job(name, "success", message)
            LOG.info(message)
            return True
        except Exception as exc:
            self.store.finish_job(name, "failed", f"{type(exc).__name__}: {exc}")
            LOG.exception("운영 DB 동기화 실패; 기존 로컬 데이터를 계속 제공합니다.")
            return False

    def backup_images(self, *, reconcile: bool = True) -> bool:
        name = "s3_backup"
        self.store.start_job(name)
        command = [
            sys.executable,
            str(ROOT / "shadow_app/images/backup.py"),
            "--out", str(self.backup_dir),
            "--prefixes", "shadow",
        ]
        try:
            result = subprocess.run(command, cwd=ROOT, check=False)
            if result.returncode:
                raise RuntimeError(f"images/backup.py exit code {result.returncode}")
            if reconcile:
                self.reconcile_images_and_reload()
            self.store.finish_job(name, "success", "Shadow S3 backup completed")
            LOG.info("Shadow S3 이미지 백업 완료")
            return True
        except Exception as exc:
            self.store.finish_job(name, "failed", f"{type(exc).__name__}: {exc}")
            LOG.exception("Shadow S3 이미지 백업 실패")
            return False

    def refresh_images_and_results(self) -> None:
        """Refresh source data, run temporary SSA backfill, then publish results."""
        with self._refresh_lock:
            self.backup_images(reconcile=False)
            if env_bool("SYNC_ENABLED", True):
                self.sync_database(reconcile=False)
            # New source rows need their downloaded image linked before backfill
            # can select them by local_image_path.
            self.reconcile_images_and_reload()
            if self.run_ssa_backfill():
                self.reconcile_images_and_reload()

    def run_ssa_backfill(self) -> bool:
        """Run the temporary daily SSA backfill while its configured window is active."""
        try:
            active = ssa_backfill_is_active()
        except ValueError as exc:
            LOG.error("SSA 백필 설정 오류: %s", exc)
            return False
        if not active:
            return False
        name = "ssa_backfill"
        self.store.start_job(name)
        command = [
            sys.executable, "-m", "shadow_app.backfill_ssa", "--all-configs", "--apply",
        ]
        try:
            result = subprocess.run(command, cwd=ROOT, check=False)
            # Exit 1 means the batch completed but one or more providers rejected
            # an image. Those rows remain eligible for the next daily retry.
            if result.returncode not in (0, 1):
                raise RuntimeError(f"backfill_ssa exit code {result.returncode}")
            status = "success" if result.returncode == 0 else "partial"
            message = "SSA backfill completed" if result.returncode == 0 else "SSA backfill completed with incomplete rows"
            self.store.finish_job(name, status, message)
            LOG.info(message)
            return True
        except Exception as exc:
            self.store.finish_job(name, "failed", f"{type(exc).__name__}: {exc}")
            LOG.exception("SSA 백필 실행 실패; 기존 결과를 계속 제공합니다.")
            return False


def ssa_backfill_is_active(today: date | None = None) -> bool:
    """Return whether the opt-in temporary backfill window includes today."""
    if not env_bool("SSA_BACKFILL_ENABLED", False):
        return False
    value = os.environ.get("SSA_BACKFILL_UNTIL", "").strip()
    if not value:
        raise ValueError("SSA_BACKFILL_UNTIL은 YYYY-MM-DD 형식의 종료일이 필요합니다.")
    try:
        until = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("SSA_BACKFILL_UNTIL은 YYYY-MM-DD 형식이어야 합니다.") from exc
    return (today or date.today()) <= until


def parse_daily_time(value: str) -> tuple[int, int]:
    try:
        hour, minute = (int(part) for part in value.split(":"))
    except (ValueError, TypeError) as exc:
        raise ValueError("S3_BACKUP_SCHEDULE은 HH:MM 형식이어야 합니다.") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("S3_BACKUP_SCHEDULE 시간이 올바르지 않습니다.")
    return hour, minute


def main() -> None:
    parser = argparse.ArgumentParser(description="Shadow 이미지 백업·결과 동기화·대시보드")
    parser.add_argument(
        "--refresh-once",
        action="store_true",
        help="이미지 백업, 운영 DB 동기화, 이미지 연결을 한 번 실행하고 종료",
    )
    args = parser.parse_args()
    load_dotenv(ROOT / ".env", override=False, interpolate=False)
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    host = os.environ.get("DASHBOARD_HOST", "0.0.0.0")
    port = int(os.environ.get("DASHBOARD_PORT", "8765"))

    app = IntegratedApp(reconcile_on_start=not args.refresh_once)
    if args.refresh_once:
        try:
            app.refresh_images_and_results()
        finally:
            app.runtime.close()
        return

    scheduler = BackgroundScheduler(timezone=os.environ.get("TZ", "Asia/Seoul"))
    if env_bool("S3_BACKUP_ENABLED", True):
        hour, minute = parse_daily_time(os.environ.get("S3_BACKUP_SCHEDULE", "03:00"))
        scheduler.add_job(
            app.refresh_images_and_results,
            CronTrigger(hour=hour, minute=minute, timezone=os.environ.get("TZ", "Asia/Seoul")),
            id="image_and_result_refresh",
            max_instances=1,
            coalesce=True,
        )
        if env_bool("S3_BACKUP_AT_START", False):
            scheduler.add_job(app.refresh_images_and_results, id="image_and_result_refresh_startup")
    scheduler.start()

    server = create_server(host, port, app.runtime)
    LOG.info(
        "Shadow dashboard: http://%s:%d (rows with images: %d)",
        host, port, app.store.count_results_with_images(),
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        scheduler.shutdown(wait=False)


if __name__ == "__main__":
    main()
