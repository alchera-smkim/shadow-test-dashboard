import errno
import io
import json
import os
import re
import select
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from shadow_app.dashboard.generator import backup_member_for_s3_key, records_from_rows, write_dashboard
from shadow_app.dashboard.image_store import BackupImageStore
from shadow_app.dashboard.preview_samples import sample_rows
from shadow_app.dashboard.server import DashboardHandler, DashboardRuntime
from shadow_app.database.store import LocalStore
from shadow_app.main import IntegratedApp, RefreshLock


def write_zip(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for key, value in entries.items():
            archive.writestr(backup_member_for_s3_key(key), value)


def dashboard_records(html):
    payload = re.search(r"const DATA=(.*?); const FIELD_META=", html, re.S).group(1)
    return json.loads(payload)


class BackupIndexTest(unittest.TestCase):
    def test_index_survives_restart_and_only_opens_new_or_changed_archives(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            images = root / "images"
            index = root / "index.sqlite3"
            old_key = "shadow/314_tx1_attempt1.jpg"
            same_key = "shadow/314_tx2_attempt2.jpg"
            removed_key = "shadow/314_tx3_attempt3.jpg"
            changed_key = "shadow/314_tx4_attempt4.jpg"
            new_key = "shadow/314_tx5_attempt5.jpg"
            keys = {old_key, same_key, removed_key, changed_key, new_key}
            changed = images / "2026-09-01.zip"
            unchanged = images / "2026-09-02.zip"
            removed = images / "2026-09-03.zip"
            added = images / "2026-09-04.zip"
            write_zip(changed, {old_key: b"old"})
            write_zip(unchanged, {same_key: b"same"})
            write_zip(removed, {removed_key: b"removed"})

            store = BackupImageStore(images, keys, index_path=index)
            self.assertEqual(store.read(old_key), b"old")
            store.close()

            with patch("shadow_app.dashboard.image_store.zipfile.ZipFile", wraps=zipfile.ZipFile) as opened:
                store = BackupImageStore(images, keys, index_path=index)
                opened.assert_not_called()
            self.addCleanup(store.close)

            write_zip(changed, {changed_key: b"changed"})
            write_zip(added, {new_key: b"new"})
            removed.unlink()
            with patch("shadow_app.dashboard.image_store.zipfile.ZipFile", wraps=zipfile.ZipFile) as opened:
                store.refresh(force=True)
                self.assertEqual([added.resolve(), changed.resolve()], [call.args[0] for call in opened.call_args_list])

            self.assertFalse(store.contains(old_key))
            self.assertFalse(store.contains(removed_key))
            self.assertEqual(b"same", store.read(same_key))
            self.assertEqual(b"changed", store.read(changed_key))
            self.assertEqual(b"new", store.read(new_key))

    def test_refresh_rolls_back_incomplete_index_and_retries_on_next_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            images = root / "images"
            first_key = "shadow/314_tx1_attempt1.jpg"
            new_key = "shadow/314_tx2_attempt2.jpg"
            write_zip(images / "a.zip", {first_key: b"initial"})
            store = BackupImageStore(images, {first_key, new_key})
            self.addCleanup(store.close)
            write_zip(images / "b.zip", {new_key: b"new"})

            with patch.object(store, "_archive_members", side_effect=RuntimeError("interrupted")):
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    store.refresh(force=True)

            self.assertEqual(b"initial", store.read(first_key))
            self.assertFalse(store.contains(new_key))
            store.refresh(force=True)
            self.assertEqual(b"new", store.read(new_key))

    def test_readers_can_use_the_previous_index_while_refresh_is_running(self):
        with tempfile.TemporaryDirectory() as directory:
            images = Path(directory)
            first_key = "shadow/314_tx1_attempt1.jpg"
            new_key = "shadow/314_tx2_attempt2.jpg"
            write_zip(images / "a.zip", {first_key: b"initial"})
            store = BackupImageStore(images, {first_key, new_key})
            self.addCleanup(store.close)
            write_zip(images / "b.zip", {new_key: b"new"})
            entered, release = threading.Event(), threading.Event()
            archive_members = store._archive_members
            failures = []

            def pause_indexing(file_id, archive):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("timed out waiting to finish indexing")
                yield from archive_members(file_id, archive)

            def refresh():
                try:
                    store.refresh(force=True)
                except Exception as exc:
                    failures.append(exc)

            with patch.object(store, "_archive_members", side_effect=pause_indexing):
                worker = threading.Thread(target=refresh)
                worker.start()
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertTrue(store.contains(first_key))
                    self.assertFalse(store.contains(new_key))
                finally:
                    release.set()
                    worker.join(5)

            self.assertFalse(worker.is_alive())
            self.assertEqual([], failures)
            self.assertTrue(store.contains(new_key))

    def test_standalone_index_can_use_a_read_only_backup_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            images = Path(directory).resolve()
            key = "shadow/314_tx1_attempt1.jpg"
            write_zip(images / "a.zip", {key: b"encrypted"})
            default_index = images / ".shadow-image-index.sqlite3"
            real_open = os.open

            def open_file(path, flags, *args, **kwargs):
                if Path(path) == default_index:
                    raise PermissionError(errno.EROFS, "read-only backup")
                return real_open(path, flags, *args, **kwargs)

            with patch("shadow_app.dashboard.image_store.os.open", side_effect=open_file):
                store = BackupImageStore(images, {key})
            try:
                self.assertEqual(b"encrypted", store.read(key))
                self.assertFalse(default_index.exists())
            finally:
                store.close()

    def test_unreadable_replacement_and_deleted_loose_image_are_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            images = Path(directory)
            zip_key = "shadow/314_tx1_attempt1.jpg"
            loose_key = "shadow/314_tx2_attempt2.jpg"
            archive = images / "a.zip"
            loose = images / backup_member_for_s3_key(loose_key)
            loose.parent.mkdir(parents=True)
            loose.write_bytes(b"loose")
            write_zip(archive, {zip_key: b"zip"})
            store = BackupImageStore(images, {zip_key, loose_key})
            self.addCleanup(store.close)

            archive.write_bytes(b"unreadable")
            loose.unlink()
            store.refresh(force=True)

            self.assertFalse(store.contains(zip_key))
            self.assertFalse(store.contains(loose_key))
            write_zip(archive, {zip_key: b"repaired"})
            store.refresh(force=True)
            self.assertEqual(b"repaired", store.read(zip_key))

    def test_archive_precedence_and_distinct_crop_identity_across_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, legacy = root / "primary", root / "legacy"
            shadow_key = "shadow/314_tx-1_attempt-1.jpg"
            crop_key = "id_crop/314_1_tx-1_123"
            distinct_crop = "id_crop/314_1_tx-1_456"
            write_zip(primary / "a.zip", {shadow_key: b"older", crop_key: b"older crop"})
            newest = primary / "z.zip"
            write_zip(newest, {shadow_key: b"newer", crop_key: b"newer crop"})
            write_zip(legacy / "legacy.zip", {shadow_key: b"legacy", crop_key: b"legacy crop"})
            loose = primary / backup_member_for_s3_key(shadow_key)
            loose.parent.mkdir(parents=True)
            loose.write_bytes(b"loose")

            store = BackupImageStore(primary, {shadow_key}, (legacy,))
            self.addCleanup(store.close)
            self.assertEqual(b"newer", store.read(shadow_key))
            self.assertEqual(b"newer crop", store.read_location(store.unique_crop_location("314", "tx-1")))

            extra = legacy / backup_member_for_s3_key(distinct_crop)
            extra.parent.mkdir(parents=True)
            extra.write_bytes(b"second crop")
            newest.unlink()
            store.refresh(force=True)
            self.assertEqual(b"older", store.read(shadow_key))
            self.assertIsNone(store.unique_crop_location("314", "tx-1"))

            extra.unlink()
            (primary / "a.zip").unlink()
            store.refresh(force=True)
            self.assertEqual(b"loose", store.read(shadow_key))
            self.assertEqual(b"legacy crop", store.read_location(store.unique_crop_location("314", "tx-1")))

    def test_id_card_fallback_requires_one_matching_object_across_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary, legacy = root / "primary", root / "legacy"
            key = "id_card/314_1_tx-1_123.jpg"
            archive = primary / "new.zip"
            write_zip(archive, {key: b"main id card"})
            with zipfile.ZipFile(archive, "a") as backup:
                backup.writestr("314/tx-1/id_card_314_1_other-tx_456.jpg.enc", b"mismatched ID")
            write_zip(legacy / "legacy.zip", {key: b"duplicate id card"})

            store = BackupImageStore(primary, set(), (legacy,))
            self.addCleanup(store.close)
            candidate = store.unique_id_card_location("314", "tx-1")
            self.assertEqual(b"main id card", store.read_location(candidate))
            self.assertIsNone(store.unique_id_card_location("315", "tx-1"))
            self.assertIsNone(store.unique_id_card_location("314", "other-tx"))

            write_zip(legacy / "second.zip", {"id_card/314_1_tx-1_456.jpg": b"another ID variant"})
            store.refresh(force=True)
            self.assertIsNone(store.unique_id_card_location("314", "tx-1"))


class DashboardStorageTest(unittest.TestCase):
    def test_dashboard_writer_streams_records_and_preserves_literal_data(self):
        source = [{"id": str(i), "message": "</script> __FIELDS__"} for i in range(100)]
        output = io.StringIO()
        self.assertEqual(len(source), write_dashboard(iter(source), output))
        html = output.getvalue()
        self.assertIn("<\\/script> __FIELDS__", html)
        self.assertEqual(source, dashboard_records(html))

    def test_refresh_keeps_previous_query_snapshot_available_and_failure_leaves_it_published(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = records_from_rows([
                dict(row, s3_image_url=f"shadow/314_tx{i}_attempt{i}.jpg")
                for i, row in enumerate(sample_rows()[:2], 1)
            ])
            write_zip(root / "sample.zip", {first["s3Path"]: b"first", second["s3Path"]: b"second"})
            runtime = DashboardRuntime(root)
            self.addCleanup(runtime.close)
            runtime.reload(iter([first]), {first["id"]: first["s3Path"]})
            previous = runtime.query_snapshot()
            original = previous.query({})
            self.assertEqual([first["id"]], [row["id"] for row in original["cases"]["rows"]])
            runtime.reload(iter([second]), {second["id"]: second["s3Path"]})
            current = runtime.query_snapshot()
            self.assertNotEqual(previous.generation, current.generation)
            self.assertEqual([second["id"]], [row["id"] for row in current.query({})["cases"]["rows"]])
            self.assertEqual(original, previous.query({}))
            self.assertEqual(first["id"], json.loads(previous.detail(first["id"]))["id"])

            def interrupted():
                yield first
                raise RuntimeError("interrupted render")

            with self.assertRaisesRegex(RuntimeError, "interrupted render"):
                runtime.reload(interrupted(), {first["id"]: first["s3Path"]})
            self.assertIs(current, runtime.query_snapshot())
            self.assertEqual([second["id"]], [row["id"] for row in current.query({})["cases"]["rows"]])

    def test_integrated_reconciliation_uses_streaming_results_and_query_http_response(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"
            images = data / "images"
            source = [dict(row) for row in sample_rows()[:2]]
            keys = ["shadow/314_tx1_attempt1.jpg", "shadow/314_tx2_attempt2.jpg"]
            for i, row in enumerate(source, 1):
                row.update(id=str(i), transaction_id=f"tx{i}", attempt_id=f"attempt{i}",
                           customer_id="314", s3_image_url=keys[i - 1])
            source[1]["created_at"] = "2026-08-24 12:00:00"
            store = LocalStore(data / "shadow.db")
            store.upsert_results(source)
            jpeg = b"\xff\xd8\xffsample"
            key = "0123456789abcdef"
            iv = b"\1" * AES.block_size
            encrypted = iv + AES.new(key.encode(), AES.MODE_CBC, iv).encrypt(pad(jpeg, AES.block_size))
            write_zip(images / "sample.zip", {keys[0]: encrypted})

            with patch.dict(os.environ, {
                "APP_DATA_DIR": str(data),
                "LOCAL_DB_PATH": str(data / "shadow.db"),
                "SHADOW_BACKUP_DIR": str(images),
                "SHADOW_LEGACY_BACKUP_DIRS": "",
                "IMPORT_CSV_IF_EMPTY": "",
            }), patch.object(LocalStore, "list_results", side_effect=AssertionError("full result list")):
                app = IntegratedApp()
            self.addCleanup(app.runtime.close)
            self.assertEqual(["1"], [row["id"] for row in store.iter_results(with_images_only=True)])
            self.assertEqual({"1": keys[0]}, app.runtime.snapshot()[1])
            self.assertTrue((data / "image-index.sqlite3").is_file())

            handler = object.__new__(DashboardHandler)
            handler.runtime = app.runtime
            handler.path = "/"
            handler.wfile = io.BytesIO()
            headers = {}
            handler.send_response = lambda code: headers.update(status=code)
            handler.send_header = lambda key, value: headers.update({key: value})
            handler.end_headers = lambda: None
            with patch.object(app.runtime, "snapshot", side_effect=AssertionError("full page snapshot")):
                handler.do_GET()
            body = handler.wfile.getvalue()
            self.assertEqual(200, headers["status"])
            self.assertEqual(len(body), int(headers["Content-Length"]))
            self.assertEqual([], dashboard_records(body.decode()))
            self.assertIn(b"const SERVER_MODE=true", body)

            handler.path = "/api/dashboard"
            handler.wfile = io.BytesIO()
            headers.clear()
            handler.do_GET()
            listing = json.loads(handler.wfile.getvalue())
            self.assertEqual(200, headers["status"])
            self.assertEqual(["1", "2"], [row["id"] for row in listing["cases"]["rows"]])
            self.assertEqual(2, listing["stats"]["total"])
            self.assertIn("2026-08-24", listing["options"]["days"])
            self.assertNotIn("values", listing["cases"]["rows"][0])
            self.assertNotIn("providerCalls", listing["cases"]["rows"][0])

            handler.path = "/api/dashboard/detail/1?generation=" + listing["generation"]
            handler.wfile = io.BytesIO()
            headers.clear()
            handler.do_GET()
            detail = json.loads(handler.wfile.getvalue())
            self.assertEqual(200, headers["status"])
            self.assertEqual("1", detail["id"])
            self.assertTrue(detail["imageAvailable"])
            self.assertIn("values", detail)
            self.assertIn("providerCalls", detail)

            handler.path = "/api/dashboard/detail/2"
            handler.wfile = io.BytesIO()
            headers.clear()
            handler.do_GET()
            missing_image_detail = json.loads(handler.wfile.getvalue())
            self.assertEqual(200, headers["status"])
            self.assertEqual("2", missing_image_detail["id"])
            self.assertFalse(missing_image_detail["imageAvailable"])
            self.assertIn("values", missing_image_detail)

            handler.path = "/api/images/2"
            handler.wfile = io.BytesIO()
            headers.clear()
            handler.do_GET()
            self.assertEqual(404, headers["status"])

            handler.path = "/api/dashboard/detail/1?generation=older"
            handler.wfile = io.BytesIO()
            headers.clear()
            handler.do_GET()
            self.assertEqual(409, headers["status"])

            handler.path = "/api/images/1?download=1"
            handler.wfile = io.BytesIO()
            headers.clear()
            with patch.object(app.runtime, "snapshot", side_effect=AssertionError("full page snapshot")), \
                    patch.dict(os.environ, {"DB_HEX_SECRET_KEY": key}):
                handler.do_GET()
            self.assertEqual(jpeg, handler.wfile.getvalue())
            self.assertEqual("image/jpeg", headers["Content-Type"])
            self.assertIn("attachment", headers["Content-Disposition"])


class RefreshConcurrencyTest(unittest.TestCase):
    def test_image_path_replacement_writes_only_changed_or_removed_links(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / "shadow.db")
            rows = [dict(row, id=str(index)) for index, row in enumerate(sample_rows()[:3], 1)]
            store.upsert_results(rows)
            store.replace_image_paths({"1": "/first.enc", "2": "/second.enc"})
            with store.connect() as db:
                db.executescript("""
                    CREATE TABLE path_updates (id TEXT NOT NULL);
                    CREATE TRIGGER record_image_path_update
                    AFTER UPDATE OF local_image_path ON shadow_results BEGIN
                        INSERT INTO path_updates VALUES (NEW.id);
                    END;
                """)

            self.assertEqual(2, store.replace_image_paths({"1": "/first.enc", "2": "/second.enc"}))
            with store.connect() as db:
                self.assertEqual([], db.execute("SELECT id FROM path_updates").fetchall())

            self.assertEqual(2, store.replace_image_paths({"1": "/first.enc", "3": "/third.enc"}))
            self.assertEqual({"1": "/first.enc", "2": None, "3": "/third.enc"}, {
                row["id"]: row["local_image_path"] for row in store.iter_results()
            })
            with store.connect() as db:
                self.assertEqual(["2", "3"], sorted(row[0] for row in db.execute("SELECT id FROM path_updates")))

    def test_image_path_replacement_rolls_back_if_clearing_a_link_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / "shadow.db")
            rows = [dict(row, id=str(index)) for index, row in enumerate(sample_rows()[:2], 1)]
            store.upsert_results(rows)
            store.replace_image_paths({"1": "/first.enc", "2": "/second.enc"})
            with store.connect() as db:
                db.executescript("""
                    CREATE TRIGGER abort_image_path_clear
                    BEFORE UPDATE OF local_image_path ON shadow_results
                    WHEN OLD.id='2' AND NEW.local_image_path IS NULL BEGIN
                        SELECT RAISE(ABORT, 'test failure');
                    END;
                """)

            with self.assertRaisesRegex(sqlite3.IntegrityError, "test failure"):
                store.replace_image_paths({"1": "/new.enc"})
            self.assertEqual({"1": "/first.enc", "2": "/second.enc"}, {
                row["id"]: row["local_image_path"] for row in store.iter_results()
            })

    def test_refresh_lock_is_reentrant_and_serializes_another_process(self):
        child_code = """
import logging
import sys
from pathlib import Path
from shadow_app.main import RefreshLock
logging.basicConfig(level=logging.INFO)
print('waiting', flush=True)
with RefreshLock(Path(sys.argv[1])):
    print('acquired', flush=True)
"""
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "shadow.db"
            lock = RefreshLock(database)
            process = None
            try:
                with lock:
                    with lock:
                        process = subprocess.Popen(
                            [sys.executable, "-c", child_code, str(database)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                        )
                        self.assertTrue(select.select([process.stdout], [], [], 5)[0])
                        self.assertEqual(b"waiting", process.stdout.readline().strip())
                        self.assertTrue(select.select([process.stderr], [], [], 5)[0])
                        self.assertIn("기다립니다", process.stderr.readline().decode())
                    self.assertFalse(select.select([process.stdout], [], [], 0.2)[0])
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(0, process.returncode, stderr)
                self.assertEqual(b"acquired", stdout.strip())
            finally:
                if process is not None and process.poll() is None:
                    process.kill()
                    process.communicate()

    def test_manual_refresh_skips_initial_reconciliation_and_publishes_after_sync(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            images = data / "images"
            key = "shadow/314_tx1_attempt1.jpg"
            row = dict(sample_rows()[0], id="1", customer_id="314", transaction_id="tx1",
                       attempt_id="attempt1", s3_image_url=key)
            store = LocalStore(data / "shadow.db")
            store.upsert_results([row])
            write_zip(images / "sample.zip", {key: b"encrypted"})

            with patch.dict(os.environ, {
                "APP_DATA_DIR": str(data),
                "LOCAL_DB_PATH": str(data / "shadow.db"),
                "SHADOW_BACKUP_DIR": str(images),
                "SHADOW_LEGACY_BACKUP_DIRS": "",
                "IMPORT_CSV_IF_EMPTY": "",
                "SYNC_ENABLED": "true",
            }):
                app = IntegratedApp(reconcile_on_start=False)
                try:
                    self.assertEqual(0, store.count_results_with_images())
                    with patch.object(app, "backup_images", return_value=True), \
                            patch.object(app, "sync_database", return_value=True), \
                            patch.object(app, "run_ssa_backfill", return_value=False), \
                            patch.object(app, "reconcile_images_and_reload", wraps=app.reconcile_images_and_reload) as reconcile:
                        app.refresh_images_and_results()
                    reconcile.assert_called_once_with()
                    self.assertEqual(1, store.count_results_with_images())
                finally:
                    app.runtime.close()


if __name__ == "__main__":
    unittest.main()
