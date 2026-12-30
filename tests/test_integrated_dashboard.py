import json
import os
import tempfile
import threading
import types
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from shadow_app.dashboard.generator import records_from_rows, render, shadow_image_matches_result
from shadow_app.dashboard.server import BackupImageStore
from shadow_app.database.source_sync import SourceSettings, SshTunnel, require_identifier, sync_once
from shadow_app.database.store import LocalStore
from shadow_app.images.backup import build_arg_parser
from shadow_app.main import IntegratedApp, ssa_backfill_is_active


class IntegratedDashboardTest(unittest.TestCase):
    def sample(self):
        return {
            "id": 1,
            "transaction_id": "tx-1",
            "s3_image_url": "shadow/314_tx-1_attempt.jpg",
            "ekyc_result": '{"success":true,"data":{"passportNo":"M123"}}',
            "attempt_id": "attempt-1",
            "customer_id": 314,
            "requested_operations": "OCR",
            "shadow_result": '{"success":true,"data":{"passport_no":"M123"}}',
            "error_details": "[]",
            "created_at": "2026-09-14 10:00:00",
            "ekyc_provider_elapsed_ms": 10,
            "shadow_provider_elapsed_ms": 12,
            "customer_name": "테스트 고객사",
            "request_path": "/api/ocr/passport-overseas",
        }

    def test_refresh_runs_image_backup_then_database_sync_then_reconcile(self):
        app = object.__new__(IntegratedApp)
        app._refresh_lock = threading.RLock()
        events = []
        app.backup_images = lambda *, reconcile=True: events.append(("backup", reconcile))
        app.sync_database = lambda *, reconcile=True: events.append(("sync", reconcile))
        app.reconcile_images_and_reload = lambda: events.append(("reconcile",))
        app.run_ssa_backfill = lambda: events.append(("backfill",)) or True

        with patch.dict(os.environ, {"SYNC_ENABLED": "true"}):
            app.refresh_images_and_results()

        self.assertEqual(
            [("backup", False), ("sync", False), ("reconcile",), ("backfill",), ("reconcile",)],
            events,
        )

    def test_refresh_can_skip_database_stage(self):
        app = object.__new__(IntegratedApp)
        app._refresh_lock = threading.RLock()
        events = []
        app.backup_images = lambda *, reconcile=True: events.append(("backup", reconcile))
        app.sync_database = lambda *, reconcile=True: events.append(("sync", reconcile))
        app.reconcile_images_and_reload = lambda: events.append(("reconcile",))
        app.run_ssa_backfill = lambda: False

        with patch.dict(os.environ, {"SYNC_ENABLED": "false"}):
            app.refresh_images_and_results()

        self.assertEqual([("backup", False), ("reconcile",)], events)

    def test_dashboard_backup_requests_only_shadow_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = object.__new__(IntegratedApp)
            app.backup_dir = root / "images"
            app.store = LocalStore(root / "shadow.db")
            with patch.dict(os.environ, {"PREFIXES": "shadow,id_crop,id_card"}), patch(
                "shadow_app.main.subprocess.run", return_value=types.SimpleNamespace(returncode=0)
            ) as run:
                self.assertTrue(app.backup_images(reconcile=False))
                command, = run.call_args.args
                self.assertEqual("shadow", build_arg_parser().parse_args(command[2:]).prefixes)
            with patch.dict(os.environ, {"PREFIXES": ""}):
                self.assertEqual("shadow", build_arg_parser().parse_args([]).prefixes)

    def test_temporary_ssa_backfill_window_is_inclusive(self):
        with patch.dict(os.environ, {
            "SSA_BACKFILL_ENABLED": "true", "SSA_BACKFILL_UNTIL": "2026-09-21",
        }, clear=False):
            self.assertTrue(ssa_backfill_is_active(datetime(2026, 9, 21).date()))
            self.assertFalse(ssa_backfill_is_active(datetime(2026, 9, 22).date()))

    def test_enabled_ssa_backfill_requires_end_date(self):
        with patch.dict(os.environ, {
            "SSA_BACKFILL_ENABLED": "true", "SSA_BACKFILL_UNTIL": "",
        }, clear=False):
            with self.assertRaisesRegex(ValueError, "종료일"):
                ssa_backfill_is_active(datetime(2026, 9, 18).date())

    def test_daily_ssa_backfill_treats_incomplete_rows_as_completed_batch(self):
        app = object.__new__(IntegratedApp)
        events = []
        app.store = types.SimpleNamespace(
            start_job=lambda name: events.append(("start", name)),
            finish_job=lambda name, status, message: events.append(("finish", name, status, message)),
        )
        with patch("shadow_app.main.ssa_backfill_is_active", return_value=True), patch(
            "shadow_app.main.subprocess.run", return_value=types.SimpleNamespace(returncode=1)
        ) as run:
            self.assertTrue(app.run_ssa_backfill())

        self.assertEqual(
            ["python", "-m", "shadow_app.backfill_ssa", "--all-configs", "--apply"],
            ["python" if value == os.sys.executable else value for value in run.call_args.args[0]],
        )
        self.assertEqual("partial", events[-1][2])

    def test_sqlite_upsert_and_dashboard_render(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / "shadow.db")
            row = self.sample()
            store.upsert_results([row])
            row["shadow_provider_elapsed_ms"] = 19
            store.upsert_results([row])

            saved = store.list_results()
            self.assertEqual(1, len(saved))
            self.assertEqual(19, saved[0]["shadow_provider_elapsed_ms"])
            html = render(records_from_rows(saved))
            self.assertIn("테스트 고객사", html)
            self.assertIn("shadow/314_tx-1_attempt.jpg", html)
            self.assertNotIn("DB 동기화", html)
            self.assertNotIn("S3 이미지 백업", html)
            self.assertIn("refreshSystemStatus", html)
            self.assertIn("고객사별 Shadow Test 설정", html)
            self.assertIn('<th>주민등록증</th><th>운전면허증</th>', html)
            self.assertIn('<th>국내여권</th><th>해외여권</th>', html)
            self.assertNotIn('<th>사용 여부</th>', html)
            self.assertNotIn('<th>주민등록증/운전면허증</th>', html)
            self.assertIn('id="outcomeFilter"', html)
            self.assertIn('id="ocrFieldFilter"', html)
            self.assertIn('id="ssaFilter"', html)
            self.assertIn('<option value="all" selected>전체 결과</option>', html)
            self.assertIn('<option value="shadow_only">Shadow만 성공</option>', html)
            self.assertIn('<option value="ekyc_only">eKYC만 성공</option>', html)
            self.assertIn('<option value="both_failure">eKYC · Shadow 모두 실패</option>', html)
            self.assertIn('<option value="passport_no">여권번호</option>', html)
            self.assertIn('<option value="id_type">ID type</option>', html)
            self.assertIn('<option value="mismatch">판정 불일치 전체</option>', html)
            self.assertIn("function caseMatches(r)", html)
            self.assertIn('id="caseSort"', html)
            self.assertNotIn("두 값이 함께 표시될 때는 항상", html)
            self.assertIn("응답시간 (ms)", html)
            self.assertNotIn("Provider 응답시간 (ms)", html)
            self.assertIn("SSA 판정 결과", html)
            self.assertIn("<h2>SSA 결과</h2>", html)
            self.assertNotIn("요청 실패는 FAKE 판정이 아닙니다", html)
            self.assertIn("신뢰도", html)
            self.assertNotIn("SSA 판정 비교", html)
            self.assertNotIn("실행 작업별 응답시간", html)
            self.assertNotIn('id="ssa"', html)
            self.assertIn('aria-label="목록 표시 설정"', html)
            self.assertIn(".cases tbody{display:block;max-height:380px;overflow-y:auto", html)
            self.assertNotIn(".table-scroll,.cases,.dialog-table{overflow:auto", html)
            self.assertNotIn("기존 eKYC 결과를 기준 정답으로 간주하지 않습니다", html)
            self.assertNotIn("상세 보기에 개인정보가 포함되어 있으므로 접근 통제가 필요합니다", html)
            self.assertIn("양쪽 값이 모두 있는 행만 대상 · 대소문자와 공백 정규화 후 한 글자라도 다르면 불일치", html)
            self.assertNotIn("시도 행 단위 비교 · 양쪽 값", html)
            self.assertNotIn("정확도 지표가 아님", html)
            self.assertNotIn("저장 시도", html)
            self.assertNotIn("attempt 기준", html)
            self.assertNotIn("Shadow 테스트 흐름", html)
            self.assertNotIn('id="conditionsDialog"', html)
            self.assertNotIn("conditionsBtn", html)
            self.assertIn('type="date" id="dateFrom"', html)
            self.assertIn('id="dateError" role="alert"', html)
            self.assertIn('function validateDateRange()', html)
            self.assertIn('시작 날짜는 종료 날짜보다 늦을 수 없습니다.', html)
            self.assertIn('type="date" id="dateTo"', html)
            self.assertNotIn('id="operation"', html)
            self.assertIn('id="documentFilter"', html)
            self.assertIn('<th>신분증</th>', html)
            self.assertNotIn('id="configSyncTime"', html)
            self.assertNotIn("전체 OFF · 선택 보존", html)
            self.assertNotIn("<th>전체 실행</th>", html)
            self.assertNotIn("<th>신분증 / 작업</th>", html)
            self.assertIn('id="fieldStatsDialog"', html)
            self.assertNotIn("이미지 저장 경로", html)
            self.assertIn('<img src="/api/images/', html)
            self.assertIn(".status.warn", html)
            self.assertIn("const outcomeClass", html)
            self.assertNotIn('"label":"문서 유형"', html)
            self.assertIn("OCR 비교 가능 건 기준", html)
            self.assertIn('<th class="center">양쪽 값 존재 건수</th><th class="center">완전 일치 건수</th>', html)
            self.assertIn("eKYC · Shadow 모두 성공", html)
            self.assertIn("eKYC · Shadow 모두 실패", html)
            self.assertNotIn("Shadow configuration", html)
            self.assertNotIn('id="configCount"', html)
            self.assertIn("r.ekycState==='failure'&&r.shadowState==='success'", html)
            self.assertNotIn("요청 식별값", html)
            self.assertIn('table class="detail-fields"', html)
            self.assertIn(".detail-fields{table-layout:fixed", html)
            self.assertIn('class="data-summary"', html)
            self.assertNotIn('class="system-strip"', html)
            self.assertIn("Shadow Test ON/OFF 설정", html)
            self.assertIn("요청 처리 결과 불일치", html)
            self.assertIn("eKYC와 Shadow의 요청 성공 여부가 다른 요청", html)
            self.assertIn("전체 결과 ${Number(status.records||0).toLocaleString()}건", html)
            self.assertIn('class="button-icon"', html)
            self.assertIn('class="button-arrow"', html)
            self.assertIn("요청별 결과 비교", html)
            self.assertIn("요청 결과 조합", html)
            self.assertIn("요청 성공 여부", html)
            self.assertIn('id="detailTitle">요청 상세</h2>', html)
            self.assertIn("<h2>OCR 결과</h2>", html)
            self.assertNotIn("성공 여부·OCR 필드 불일치만", html)
            self.assertIn("attempt_id (요청 시도별 ID)", html)
            self.assertIn("<small>transaction_id</small>", html)
            self.assertIn("#detailDialog .dialog-head{align-items:center", html)
            self.assertIn("#detailDialog .dialog-head .close-btn{height:34px", html)
            self.assertIn(".detail-fields th:last-child,.detail-fields td:last-child{text-align:center}", html)
            self.assertIn('id="themeToggle"', html)
            self.assertIn('html[data-theme="light"]', html)
            self.assertIn("localStorage.setItem('shadow-theme',next)", html)
            self.assertIn("localStorage.getItem('shadow-theme')||'light'", html)
            self.assertIn(".cases .status.good{background:", html)
            self.assertIn(".cases .status.bad{background:", html)
            self.assertIn(".detail-fields .status.good{background:", html)
            self.assertIn(".detail-fields .status.bad{background:", html)
            self.assertIn("function characterDiff(leftValue,rightValue)", html)
            self.assertIn('class="diff-legend"', html)
            self.assertIn(".diff-ekyc{background:", html)
            self.assertIn(".diff-shadow{background:", html)

    def test_ssa_result_and_confidence_are_extracted_for_detail(self):
        row = self.sample()
        row["ekyc_result"] = (
            '{"success":true,"data":{"id_real":true,"id_confidence":"0.91"}}'
        )
        row["shadow_result"] = (
            '{"success":true,"data":{"idReal":false,"idConfidence":"0.63"}}'
        )

        record = records_from_rows([row])[0]

        self.assertIs(True, record["ssaEkyc"])
        self.assertIs(False, record["ssaShadow"])
        self.assertEqual("0.91", record["ssaConfidenceEkyc"])
        self.assertEqual("0.63", record["ssaConfidenceShadow"])

    def test_provider_identity_follows_database_column_not_key_style(self):
        row = self.sample()
        row["ekyc_result"] = (
            '{"success":true,"data":{"mrz1":"SHADOW-MRZ","user_name":"SHADOW NAME",'
            '"birth_date":"","passport_no":"S123","id_real":true}}'
        )
        row["shadow_result"] = (
            '{"success":true,"data":{"mrz1":"EKYC-MRZ","userName":"EKYC NAME",'
            '"birthDate":"19900101","passportNo":"E123","idType":"4"}}'
        )

        record = records_from_rows([row])[0]

        self.assertEqual("SHADOW NAME", record["values"]["user_name"]["ekyc"])
        self.assertEqual("EKYC NAME", record["values"]["user_name"]["shadow"])
        self.assertEqual("SHADOW-MRZ", record["values"]["mrz1"]["ekyc"])
        self.assertEqual("EKYC-MRZ", record["values"]["mrz1"]["shadow"])
        self.assertEqual("", record["values"]["birth_date"]["ekyc"])
        self.assertFalse(record["fields"]["birth_date"]["comparable"])

    def test_empty_ocr_value_is_not_counted_as_present(self):
        row = self.sample()
        row["ekyc_result"] = '{"success":true,"data":{"gender":"<","nationality":"DEU"}}'
        row["shadow_result"] = '{"success":true,"data":{"gender":"","nationality":"DEU"}}'

        record = records_from_rows([row])[0]

        self.assertEqual("<", record["values"]["gender"]["ekyc"])
        self.assertEqual("", record["values"]["gender"]["shadow"])
        self.assertFalse(record["fields"]["gender"]["comparable"])
        self.assertTrue(record["fields"]["gender"]["mismatched"])
        self.assertIn("gender", record["mismatches"])

    def test_provider_wide_empty_ocr_data_is_not_reported_as_field_mismatches(self):
        row = self.sample()
        row["ekyc_result"] = (
            '{"success":false,"data":{"mrz1":"","gender":"",'
            '"user_name":"","nationality":""}}'
        )
        row["shadow_result"] = (
            '{"success":true,"data":{"mrz1":"P<USA","gender":"F",'
            '"userName":"JANE DOE","nationality":"USA"}}'
        )

        record = records_from_rows([row])[0]

        self.assertEqual([], record["mismatches"])
        self.assertFalse(record["fields"]["gender"]["comparable"])
        self.assertFalse(record["fields"]["gender"]["mismatched"])

    def test_both_empty_ocr_values_are_not_a_mismatch(self):
        row = self.sample()
        row["ekyc_result"] = '{"success":true,"data":{"gender":""}}'
        row["shadow_result"] = '{"success":true,"data":{"gender":null}}'

        record = records_from_rows([row])[0]

        self.assertFalse(record["fields"]["gender"]["comparable"])
        self.assertFalse(record["fields"]["gender"]["mismatched"])
        self.assertNotIn("gender", record["mismatches"])

    def test_provider_fields_accept_camel_and_snake_case_inside_data(self):
        row = self.sample()
        row["ekyc_result"] = (
            '{"success":true,"data":{"mrz1":"E-MRZ","user_name":"E NAME",'
            '"birth_date":"19900101","passport_no":"E123"}}'
        )
        row["shadow_result"] = (
            '{"success":true,"data":{"mrz1":"S-MRZ","user_name":"S NAME",'
            '"birth_date":"19910101","passport_no":"S123"}}'
        )

        record = records_from_rows([row])[0]

        self.assertEqual("E-MRZ", record["values"]["mrz1"]["ekyc"])
        self.assertEqual("S-MRZ", record["values"]["mrz1"]["shadow"])
        self.assertEqual("E NAME", record["values"]["user_name"]["ekyc"])
        self.assertEqual("S NAME", record["values"]["user_name"]["shadow"])
        self.assertTrue(record["fields"]["passport_no"]["comparable"])

    def test_config_snapshot_replaces_old_rows_and_keeps_names(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / "shadow.db")
            store.replace_configs([
                {"customer_id": 314, "customer_name": "A", "enabled": 1,
                 "updated_at": datetime(2026, 9, 14, 10, 0)},
                {"customer_id": 332, "customer_name": "B", "enabled": 0,
                 "updated_at": None},
            ])
            status = store.status()
            self.assertEqual(2, len(status["configs"]))
            self.assertEqual("A", status["configs"][0]["customer_name"])
            self.assertTrue(status["configs_synced_at"])
            store.replace_configs([{"customer_id": 314, "customer_name": "A", "enabled": 0}])
            self.assertEqual(1, len(store.list_configs()))
            self.assertEqual(0, store.list_configs()[0]["enabled"])

    def test_job_status_keeps_last_success_after_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / "shadow.db")
            store.start_job("database_sync")
            store.finish_job("database_sync", "success", "ok")
            success_at = store.status()["jobs"][0]["last_success_at"]
            store.start_job("database_sync")
            store.finish_job("database_sync", "failed", "connection failed")
            job = store.status()["jobs"][0]
            self.assertEqual("failed", job["status"])
            self.assertEqual(success_at, job["last_success_at"])

    def test_empty_database_still_renders(self):
        self.assertNotIn("__DATA__", render([]))

    def test_image_store_reads_existing_legacy_backup_directory(self):
        key = "shadow/314_tx-1_attempt.jpg"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "data" / "images"
            legacy = root / "download"
            encrypted = legacy / "314" / "tx-1" / "shadow_314_tx-1_attempt.jpg.enc"
            encrypted.parent.mkdir(parents=True)
            encrypted.write_bytes(b"legacy encrypted image")

            store = BackupImageStore(primary, {key}, (legacy,))

            self.assertEqual(b"legacy encrypted image", store.read(key))
            self.assertIn(str(legacy), store.display_path(key))
            self.assertEqual(str(encrypted.resolve()), store.matched_path(key))

    def test_image_store_does_not_rescan_until_forced(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = "shadow/314_tx-1_attempt-1.jpg"
            store = BackupImageStore(root, {key})
            encrypted = root / "314" / "tx-1" / "shadow_314_tx-1_attempt-1.jpg.enc"
            encrypted.parent.mkdir(parents=True)
            encrypted.write_bytes(b"encrypted")

            self.assertFalse(store.contains(key))
            store.refresh(force=True)
            self.assertTrue(store.contains(key))

    def test_image_store_reads_nested_legacy_zip_unknown_member(self):
        key = "shadow/314_tx-1_attempt.jpg"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "data" / "images"
            legacy = root / "download"
            archive = legacy / "old-runs" / "2026-09-10.zip"
            archive.parent.mkdir(parents=True)
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr(
                    "2026-09-10/314/unknown/shadow_314_tx-1_attempt.jpg.enc",
                    b"legacy zip encrypted image",
                )

            store = BackupImageStore(primary, {key}, (legacy,))

            self.assertEqual(b"legacy zip encrypted image", store.read(key))
            self.assertIn(str(archive), store.matched_path(key))

    def test_image_store_finds_one_unambiguous_id_crop_by_transaction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            primary = root / "data" / "images"
            legacy = root / "download"
            crop = legacy / "277" / "tx-1" / "id_crop_277_1_tx-1_123.enc"
            crop.parent.mkdir(parents=True)
            crop.write_bytes(b"crop encrypted image")

            store = BackupImageStore(primary, set(), (legacy,))
            location = store.unique_crop_location("277", "tx-1")

            self.assertIsNotNone(location)
            self.assertEqual(b"crop encrypted image", store.read_location(location))

    def test_integrated_app_displays_id_card_without_exposing_a_replay_image(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"
            legacy = root / "download"
            crop = legacy / "314" / "tx-1" / "id_crop_314_1_tx-1_123.enc"
            crop.parent.mkdir(parents=True)
            crop.write_bytes(b"crop encrypted image")
            id_card = crop.with_name("id_card_314_1_tx-1_456.jpg.enc")
            id_card.write_bytes(b"id card encrypted image")
            store = LocalStore(data / "shadow.db")
            row = self.sample()
            store.upsert_results([row])
            store.replace_image_paths({"1": str(crop)})

            with patch.dict(os.environ, {
                "APP_DATA_DIR": str(data),
                "LOCAL_DB_PATH": str(data / "shadow.db"),
                "SHADOW_BACKUP_DIR": str(data / "images"),
                "SHADOW_LEGACY_BACKUP_DIRS": str(legacy),
                "IMPORT_CSV_IF_EMPTY": "",
            }):
                app = IntegratedApp()

            self.addCleanup(app.runtime.close)
            self.assertIsNone(store.list_results()[0]["local_image_path"])
            reference = app.runtime.image_reference("1")
            self.assertEqual(id_card.resolve(), reference.container)
            detail = json.loads(app.runtime.query_snapshot().detail("1"))
            self.assertTrue(detail["imageAvailable"])
            self.assertEqual("id_card", detail["imageSource"])

            id_card.unlink()
            app.reconcile_images_and_reload()
            self.assertIsNone(app.runtime.image_reference("1"))
            detail = json.loads(app.runtime.query_snapshot().detail("1"))
            self.assertFalse(detail["imageAvailable"])

    def test_integrated_app_does_not_share_id_card_between_multiple_attempts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"
            legacy = root / "download"
            id_card = legacy / "314" / "tx-1" / "id_card_314_1_tx-1_123.jpg.enc"
            id_card.parent.mkdir(parents=True)
            id_card.write_bytes(b"id card encrypted image")
            store = LocalStore(data / "shadow.db")
            first = self.sample()
            second = {**self.sample(), "id": 2, "attempt_id": "attempt-2",
                      "s3_image_url": "shadow/314_tx-1_attempt-2.jpg"}
            store.upsert_results([first, second])

            with patch.dict(os.environ, {
                "APP_DATA_DIR": str(data),
                "LOCAL_DB_PATH": str(data / "shadow.db"),
                "SHADOW_BACKUP_DIR": str(data / "images"),
                "SHADOW_LEGACY_BACKUP_DIRS": str(legacy),
                "IMPORT_CSV_IF_EMPTY": "",
            }):
                app = IntegratedApp()

            self.addCleanup(app.runtime.close)
            self.assertEqual([], store.list_results(with_images_only=True))
            self.assertEqual({}, app.runtime.snapshot()[1])

    def test_only_results_with_matched_local_images_are_listed(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / "shadow.db")
            first = self.sample()
            second = {**self.sample(), "id": 2, "attempt_id": "attempt-2"}
            store.upsert_results([first, second])

            store.replace_image_paths({"1": "/data/images/2026-09-14.zip :: image.enc"})

            visible = store.list_results(with_images_only=True)
            self.assertEqual(["1"], [row["id"] for row in visible])
            self.assertEqual(1, store.status()["records"])
            self.assertEqual(2, store.count_results())

    def test_shadow_image_must_match_transaction_and_attempt(self):
        key = "shadow/314_tx-1_attempt-1.bin"
        self.assertTrue(shadow_image_matches_result(key, "tx-1", "attempt-1"))
        self.assertFalse(shadow_image_matches_result(key, "tx-2", "attempt-1"))
        self.assertFalse(shadow_image_matches_result(key, "tx-1", "attempt-2"))
        self.assertFalse(shadow_image_matches_result("idcard/314_x_tx-1_attempt-1.bin", "tx-1", "attempt-1"))

    def test_integrated_app_persists_and_serves_only_existing_image_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"
            image = data / "images" / "314" / "tx-1" / "shadow_314_tx-1_attempt-1.jpg.enc"
            image.parent.mkdir(parents=True)
            image.write_bytes(b"encrypted")
            store = LocalStore(data / "shadow.db")
            row = self.sample()
            row["s3_image_url"] = "shadow/314_tx-1_attempt-1.jpg"
            store.upsert_results([row])

            with patch.dict(os.environ, {
                "APP_DATA_DIR": str(data),
                "LOCAL_DB_PATH": str(data / "shadow.db"),
                "SHADOW_BACKUP_DIR": str(data / "images"),
                "SHADOW_LEGACY_BACKUP_DIRS": "",
                "IMPORT_CSV_IF_EMPTY": "",
            }):
                app = IntegratedApp()

            visible = store.list_results(with_images_only=True)
            self.assertEqual(1, len(visible))
            self.addCleanup(app.runtime.close)
            self.assertEqual(str(image.resolve()), visible[0]["local_image_path"])
            self.assertEqual({"1": row["s3_image_url"]}, app.runtime.snapshot()[1])

            image.unlink()
            self.assertEqual(0, app.reconcile_images_and_reload())
            self.assertIsNone(store.list_results()[0]["local_image_path"])
            self.assertIsNone(app.runtime.image_reference("1"))
            query = app.runtime.query_snapshot()
            self.assertEqual(["1"], [row["id"] for row in query.query({})["cases"]["rows"]])

    def test_direct_database_mode_does_not_open_ssh(self):
        settings = SourceSettings("db.internal", 3306, "ekyc", "reader", "secret")
        with SshTunnel(settings) as target:
            self.assertEqual(("db.internal", 3306), target)

    def test_bastion_password_is_required_for_password_authentication(self):
        settings = SourceSettings(
            "db.internal", 3306, "ekyc", "reader", "secret",
            bastion_host="bastion.internal", bastion_user="alchera",
        )
        with self.assertRaisesRegex(ValueError, "BASTION_PASSWORD"):
            settings.validate()
        valid = SourceSettings(
            "db.internal", 3306, "ekyc", "reader", "secret",
            bastion_host="bastion.internal", bastion_user="alchera",
            bastion_password="password",
        )
        valid.validate()

    def test_table_identifier_is_restricted(self):
        self.assertEqual("customers", require_identifier("customers", "table"))
        with self.assertRaises(ValueError):
            require_identifier("customers; DROP TABLE x", "table")

    def test_source_rows_are_persisted_and_cursor_advances(self):
        source_row = self.sample()
        source_row["created_at"] = datetime(2026, 9, 14, 10, 0, 0)
        self_outer = self

        class Cursor:
            def __init__(self):
                self.sql = ""

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def execute(self, sql, params=None):
                self.sql = sql
                self.params = params

            def fetchone(self):
                if "SHOW COLUMNS" in self.sql:
                    return {"Field": "request_path"} if self.params == ("request_path",) else None
                return {"sync_until": datetime(2026, 9, 14, 11, 0, 0)}

            def fetchall(self):
                if "LEFT JOIN `ocr_ssa_shadow_configs`" in self.sql:
                    for column in ("idcard", "driver_license", "passport", "passport_overseas", "alien", "alien_back"):
                        self_outer.assertIn("sc." + column, self.sql)
                    return [{"customer_id": 314, "customer_name": "테스트 고객사",
                             "enabled": 1, "idcard": 0, "passport_overseas": 2, "alien_back": 0,
                             "updated_at": datetime(2026, 9, 14, 9, 0)}]
                self_outer.assertIn("r.request_path", self.sql)
                self_outer.assertIn("NULL AS document_type", self.sql)
                self_outer.assertIn("NULL AS request_options", self.sql)
                self_outer.assertIn("NULL AS provider_calls", self.sql)
                return [source_row]

        class Connection:
            def cursor(self):
                return Cursor()

            def close(self):
                pass

        pymysql = types.ModuleType("pymysql")
        cursors = types.ModuleType("pymysql.cursors")
        cursors.DictCursor = object
        pymysql.connect = lambda **kwargs: Connection()

        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / "shadow.db")
            settings = SourceSettings(
                "db.internal", 3306, "ekyc", "reader", "secret",
                initial_since="2026-09-14 00:00:00",
            )
            with patch.dict("sys.modules", {"pymysql": pymysql, "pymysql.cursors": cursors}):
                self.assertEqual(1, sync_once(store, settings))
            self.assertEqual(1, store.count_results())
            self.assertEqual("/api/ocr/passport-overseas", store.list_results()[0]["request_path"])
            self.assertEqual("passport_overseas", records_from_rows(store.list_results())[0]["document"])
            self.assertEqual("2026-09-14 10:00:00", store.get_state("source_last_created_at"))
            self.assertEqual(1, store.list_configs()[0]["enabled"])
            self.assertEqual(0, store.list_configs()[0]["idcard"])
            self.assertEqual(2, store.list_configs()[0]["passport_overseas"])


if __name__ == "__main__":
    unittest.main()
