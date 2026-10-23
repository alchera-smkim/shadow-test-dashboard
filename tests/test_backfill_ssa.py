import json
import io
import tempfile
import unittest
import urllib.error
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from shadow_app.backfill_ssa import (
    extract_ssa_fields,
    has_ssa_fields,
    load_candidates,
    merge_ssa_fields,
    ProviderSettings,
    read_encrypted_locator,
    render_form,
    update_local_results,
    process_providers,
    ProviderRequestError,
    report_attempts,
)
from shadow_app.database.store import LocalStore


class SsaBackfillTest(unittest.TestCase):
    def setUp(self):
        legacy = patch.dict("os.environ", {"SHADOW_BACKFILL_LEGACY_UNTIL": "2026-09-24"})
        legacy.start()
        self.addCleanup(legacy.stop)

    def provider(self):
        return ProviderSettings("test", "https://test.example/ocr", "image", {},
                                {"ssa_mode": "true"}, 30, 2, "synthetic-token", None)

    def response(self, payload, status=200):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value = response
        response.status = status
        response.read.return_value = json.dumps(payload).encode()
        return response

    def http_error(self, code=400):
        return urllib.error.HTTPError(
            "https://test.example/ocr", code, "error", {},
            io.BytesIO(json.dumps({
                "success": False, "error_code": "O003",
                "message": "Requested ID type is invalid.",
                "data": {"passport_no": "DO_NOT_LOG"},
                "jwt": "DO_NOT_LOG",
            }).encode()),
        )

    def test_serialized_multipart_diagnostics_on_http_failure(self):
        image = b"\xff\xd8\xffPRIVATE_IMAGE"
        for form, expected in [
            ({"ssa_mode": "true"}, "true"),
            ({"ssa_mode": True}, "true"),
            ({"ssa_mode": False}, "false"),
            ({"ssa_mode": "false"}, "false"),
            ({}, None),
        ]:
            with self.subTest(form=form):
                events = []
                provider = replace(self.provider(), form={**form, "password": "PRIVATE_SECRET"},
                                   url="https://test.example/ocr?token=PRIVATE_QUERY")
                with patch("urllib.request.urlopen", side_effect=self.http_error()) as http:
                    with self.assertRaises(ProviderRequestError):
                        provider.request(image, "19.jpg", {}, events.append)
                request = events[0]["request"]
                self.assertTrue(request["is_multipart"])
                self.assertTrue(request["closing_boundary_present"])
                self.assertEqual(request["defects"], [])
                self.assertEqual(request["body_bytes"], len(http.call_args.args[0].data))
                parts = {part["name"]: part for part in request["parts"]}
                self.assertEqual(request["ssa_mode_present"], expected is not None)
                if expected is not None:
                    self.assertEqual(parts["ssa_mode"]["value"], expected)
                    self.assertEqual(parts["ssa_mode"]["content_type"], "application/json")
                    self.assertTrue(parts["ssa_mode"]["content_type_explicit"])
                    self.assertIn(
                        b'Content-Type: application/json\r\n\r\n' + expected.encode() + b'\r\n',
                        http.call_args.args[0].data,
                    )
                self.assertFalse(request["extract_face_present"])
                self.assertEqual(parts["image"]["content_type"], "image/jpeg")
                self.assertEqual(request["image_signature_type"], "image/jpeg")
                self.assertTrue(parts["image"]["matches_image"])
                self.assertEqual(parts["image"]["bytes"], len(image))
                self.assertEqual(parts["image"]["filename"], "19.jpg")
                serialized = json.dumps(events)
                for secret in ("PRIVATE_IMAGE", "PRIVATE_SECRET", "PRIVATE_QUERY", "synthetic-token"):
                    self.assertNotIn(secret, serialized)

    def test_quram_400_does_not_block_shadow_and_partial_success_survives_sync(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "shadow.db"
            store = LocalStore(path)
            row = dict(id="19", transaction_id="tx", attempt_id="attempt", customer_id="332",
                       created_at="2026-09-01", requested_operations="OCR_SSA", ekyc_result='{"data":{"passport_no":"P1"}}',
                       shadow_result="{}", local_image_path="/image.enc")
            store.upsert_results([row])
            audit = io.StringIO()
            with patch("urllib.request.urlopen", side_effect=[
                self.http_error(), self.response({"success": True, "data": {
                    "id_real": False, "id_confidence": 0, "user_name": "DO_NOT_LOG",
                }}),
            ]) as http:
                statuses = process_providers(
                    row, b"image", {"quram": self.provider(), "shadow": self.provider()},
                    path, audit, "run1", True, False,
                )
            self.assertEqual({"quram": "failed", "shadow": "succeeded"}, statuses)
            self.assertEqual(2, http.call_count)  # no retries on 400
            self.assertNotIn("DO_NOT_LOG", audit.getvalue())
            self.assertIn("Requested ID type is invalid.", audit.getvalue())
            with store.connect() as db:
                events = [json.loads(r[0]) for r in db.execute(
                    "SELECT detail_json FROM ssa_backfill_attempts ORDER BY sequence")]
                self.assertEqual([400, 200], [e["http_status"] for e in events])
                self.assertEqual("null", db.execute("SELECT quram FROM ssa_backfills").fetchone()[0])
            store.upsert_results([row])
            refreshed = store.list_results()[0]
            from shadow_app.dashboard.generator import records_from_rows
            record = records_from_rows([refreshed])[0]
            self.assertNotIn("ssaBackfill", record)
            self.assertNotIn("ssaSources", record)
            self.assertNotIn("ssa_backfill", refreshed)
            self.assertEqual(row["ekyc_result"], refreshed["ekyc_result"])
            self.assertTrue(has_ssa_fields(refreshed["shadow_result"]))
            # Resume leaves both the failed provider and prior Shadow value alone.
            with patch("urllib.request.urlopen", return_value=self.response(
                {"data": {"id_real": True, "id_confidence": 0.9}}
            )) as http:
                resumed = process_providers(
                    refreshed, b"image", {"quram": self.provider(), "shadow": self.provider()},
                    path, audit, "run2", True, False,
                )
            self.assertEqual(0, http.call_count)
            self.assertEqual("skipped_failed", resumed["quram"])
            self.assertEqual("skipped_existing", resumed["shadow"])
            self.assertEqual([], load_candidates(path, (), "", "", None, False, True))
            store.upsert_results([row])
            final = store.list_results()[0]
            self.assertFalse(has_ssa_fields(final["ekyc_result"]))
            self.assertIs(False, json.loads(final["shadow_result"])["data"]["id_real"])
            with patch("sys.stdout", new_callable=io.StringIO) as output:
                report_attempts(path, "19")
            self.assertIn("O003", output.getvalue())

    def test_missing_pair_and_semantic_failure_do_not_save_as_success(self):
        for payload, error in [
            ({"success": True, "data": {"id_real": None}}, "missing_ssa_fields"),
            ({"success": False, "data": {"id_real": True, "id_confidence": 0.9}}, "provider_rejected"),
        ]:
            events = []
            with patch("urllib.request.urlopen", return_value=self.response(payload)) as http:
                with self.assertRaises(ProviderRequestError):
                    self.provider().request(b"x", "x.jpg", {}, events.append)
            self.assertEqual(1, http.call_count)
            self.assertEqual(error, events[0]["error_type"])
            self.assertTrue(events[0]["response_received"])
            self.assertNotIn("ssa", events[0])

    def test_server_error_and_transport_retry_history_is_preserved(self):
        events = []
        with patch("urllib.request.urlopen", side_effect=[
            self.http_error(503), urllib.error.URLError("DO_NOT_LOG"),
            self.response({"data": {"id_real": True, "id_confidence": 0.9}}),
        ]), patch("time.sleep"):
            pair = self.provider().request(b"x", "x.jpg", {}, events.append)
        self.assertEqual((True, 0.9), pair)
        self.assertEqual([1, 2, 3], [e["attempt"] for e in events])
        self.assertEqual([True, False, True], [e["response_received"] for e in events])
        self.assertNotIn("DO_NOT_LOG", json.dumps(events))

    def test_auth_errors_are_distinguished_and_do_not_log_tokens(self):
        token = unittest.mock.Mock()
        token.token.side_effect = self.http_error(401)
        provider = replace(self.provider(), bearer_token="", token_provider=token)
        events = []
        with patch("urllib.request.urlopen") as http:
            with self.assertRaises(ProviderRequestError):
                provider.request(b"x", "x.jpg", {}, events.append)
        http.assert_not_called()
        self.assertEqual("auth", events[0]["stage"])
        self.assertEqual(401, events[0]["http_status"])
        self.assertNotIn("DO_NOT_LOG", json.dumps(events))

    def test_dry_run_records_diagnostics_without_sqlite_changes(self):
        row = dict(id="19", customer_id="332", transaction_id="tx", attempt_id="a",
                   local_image_path="/x", created_at="2026-09-01", requested_operations="OCR_SSA", ekyc_result="{}", shadow_result="{}")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "must-not-exist.db"
            with patch("urllib.request.urlopen", side_effect=[self.http_error(), self.http_error()]):
                statuses = process_providers(
                    row, b"x", {"quram": self.provider(), "shadow": self.provider()},
                    path, io.StringIO(), "dry", False, False,
                )
            self.assertFalse(path.exists())
            self.assertEqual({"quram": "failed", "shadow": "failed"}, statuses)

    def test_extracts_supported_response_shapes_and_false_values(self):
        self.assertEqual(
            (False, 0.0),
            extract_ssa_fields({"success": True, "data": {"id_Real": False, "id_confidence": 0.0}}),
        )
        self.assertEqual(
            (True, "0.93"),
            extract_ssa_fields({"result": {"data": {"idReal": True, "idConfidence": "0.93"}}}),
        )

    def test_merge_preserves_ocr_and_normalizes_ssa_keys(self):
        original = json.dumps({
            "success": True,
            "data": {"passportNo": "M123", "id_Real": False, "idConfidence": "0.1"},
        })
        merged = json.loads(merge_ssa_fields(original, True, "0.98"))
        self.assertEqual("M123", merged["data"]["passportNo"])
        self.assertIs(True, merged["data"]["id_real"])
        self.assertEqual("0.98", merged["data"]["id_confidence"])
        self.assertNotIn("id_Real", merged["data"])
        self.assertNotIn("idConfidence", merged["data"])
        self.assertTrue(has_ssa_fields(merged))

    def test_reads_zip_member_locator(self):
        with tempfile.TemporaryDirectory() as directory:
            archive_path = Path(directory) / "images.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("1/a/image.enc", b"encrypted")
            self.assertEqual(
                b"encrypted",
                read_encrypted_locator(f"{archive_path} :: 1/a/image.enc", 100),
            )

    def test_load_candidates_defaults_to_disabled_and_skips_complete_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "shadow.db"
            store = LocalStore(database)
            base = {
                "transaction_id": "tx",
                "s3_image_url": "shadow/1_tx_a",
                "attempt_id": "a",
                "requested_operations": "OCR_SSA",
                "error_details": None,
                "created_at": "2026-09-01 00:00:00",
                "ekyc_provider_elapsed_ms": 1,
                "shadow_provider_elapsed_ms": 1,
                "customer_name": "customer",
            }
            store.upsert_results([
                {**base, "id": "disabled", "customer_id": "1", "ekyc_result": "{}", "shadow_result": "{}"},
                {**base, "id": "enabled", "customer_id": "2", "ekyc_result": "{}", "shadow_result": "{}"},
                {
                    **base, "id": "complete", "customer_id": "1",
                    "ekyc_result": '{"data":{"id_real":true,"id_confidence":1}}',
                    "shadow_result": '{"data":{"id_real":true,"id_confidence":1}}',
                },
            ])
            store.replace_configs([
                {"customer_id": "1", "customer_name": "disabled", "enabled": 0},
                {"customer_id": "2", "customer_name": "enabled", "enabled": 1},
            ])
            store.replace_image_paths({
                "disabled": "/tmp/a.enc", "enabled": "/tmp/b.enc", "complete": "/tmp/c.enc",
            })

            rows = load_candidates(database, (), "", "", None, False, False)
            self.assertEqual(["disabled"], [row["id"] for row in rows])
            rows = load_candidates(database, (), "", "", None, False, True)
            self.assertEqual(["disabled", "enabled"], [row["id"] for row in rows])

    def test_candidates_and_requests_skip_failures_per_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "shadow.db"
            store = LocalStore(path)
            base = dict(transaction_id="tx", attempt_id="a", customer_id="1",
                        created_at="2026-09-01", requested_operations="OCR_SSA",
                        local_image_path="/image.enc", shadow_result="{}")
            rows = [
                dict(base, id="1", ekyc_result='{"success":false}',
                     shadow_result='{"result":{"code":"E0001"},"content":{}}'),
                dict(base, id="2", ekyc_result='{"result":{"code":"E0001"}}'),
                dict(base, id="3", ekyc_result="{}"),
            ]
            store.upsert_results(rows)
            store.replace_image_paths({r["id"]: "/image.enc" for r in rows})
            selected = load_candidates(path, (), "", "", 1, False, True)
            self.assertEqual(["2"], [r["id"] for r in selected])
            with patch("urllib.request.urlopen", return_value=self.response(
                {"success": True, "data": {"id_real": False, "id_confidence": 0}}
            )) as http:
                statuses = process_providers(
                    selected[0], b"image", {"quram": self.provider(), "shadow": self.provider()},
                    path, io.StringIO(), "run", True, False,
                )
            self.assertEqual(1, http.call_count)
            self.assertEqual({"quram": "skipped_failed", "shadow": "succeeded"}, statuses)
            self.assertEqual(["3"], [r["id"] for r in load_candidates(
                path, (), "", "", None, False, True)])
            self.assertEqual(3, len(load_candidates(path, (), "", "", None, True, True)))
            with patch("urllib.request.urlopen", return_value=self.response(
                {"data": {"id_real": True, "id_confidence": 1}}
            )) as http:
                process_providers(
                    rows[0], b"image", {"quram": self.provider(), "shadow": self.provider()},
                    path, io.StringIO(), "forced", True, True,
                )
            self.assertEqual(2, http.call_count)

    def test_form_templates_use_row_metadata(self):
        self.assertEqual(
            {"transactionId": "tx-1", "static": "SSA"},
            render_form(
                {"transactionId": "{transaction_id}", "static": "SSA"},
                {"transaction_id": "tx-1"},
            ),
        )

    def test_boolean_options_normalize_and_invalid_values_fail_before_http(self):
        self.assertEqual(
            render_form({"ssa_mode": True, "extract_face": "false", "secret_mode": False,
                         "mask_mode": " TRUE ", "label": "true"}, {}),
            {"ssa_mode": True, "extract_face": False, "secret_mode": False,
             "mask_mode": True, "label": "true"},
        )
        with patch("urllib.request.urlopen") as http:
            with self.assertRaises(ProviderRequestError):
                replace(self.provider(), form={"ssa_mode": "invalid"}).request(b"image", "19.jpg", {})
            http.assert_not_called()

    def test_local_backfill_survives_source_refresh_and_keeps_new_ocr(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "shadow.db"
            store = LocalStore(database)
            store.upsert_results([{
                "id": "row-1", "transaction_id": "tx", "s3_image_url": "shadow/1_tx_a",
                "ekyc_result": '{"data":{"passport_no":"M123"}}', "attempt_id": "a",
                "customer_id": "1", "requested_operations": "OCR_SSA", "shadow_result": "{}",
                "error_details": None, "created_at": "2026-09-01 00:00:00",
                "ekyc_provider_elapsed_ms": 1, "shadow_provider_elapsed_ms": 1,
                "customer_name": "customer",
            }])
            update_local_results(database, "row-1", (True, 0.9), (False, 0.2))
            row = store.list_results()[0]
            self.assertTrue(has_ssa_fields(row["ekyc_result"]))
            self.assertTrue(has_ssa_fields(row["shadow_result"]))
            self.assertEqual("M123", json.loads(row["ekyc_result"])["data"]["passport_no"])
            incoming = {
                **row,
                "ekyc_result": '{"data":{"passport_no":"M456","idReal":false}}',
                "shadow_result": '{"data":{"id_real":true,"id_confidence":1}}',
            }
            store.upsert_results([incoming, {
                **incoming, "id": "new-row",
            }])
            refreshed = {r["id"]: r for r in store.list_results()}
            ekyc = json.loads(refreshed["row-1"]["ekyc_result"])["data"]
            shadow = json.loads(refreshed["row-1"]["shadow_result"])["data"]
            self.assertEqual("M456", ekyc["passport_no"])
            self.assertEqual((True, 0.9), (ekyc["id_real"], ekyc["id_confidence"]))
            self.assertNotIn("idReal", ekyc)
            self.assertEqual((False, 0.2), (shadow["id_real"], shadow["id_confidence"]))
            self.assertEqual(incoming["shadow_result"], refreshed["new-row"]["shadow_result"])
            update_local_results(database, "row-1", (False, 0.1), (True, 0.8))
            store.upsert_results([incoming])
            self.assertFalse(json.loads(store.list_results()[1]["ekyc_result"])["data"]["id_real"])

    def test_ais_kyc_provider_contract_is_the_default(self):
        with patch.dict("os.environ", {
            "USEB_API_ADDRESS": "https://quram.example",
            "USEB_AUTH_API_ADDRESS": "https://auth.example",
            "USEB_BASIC_AUTH": "credential",
            "OCR_SSA_SHADOW_API_ADDRESS": "https://shadow.example",
        }, clear=True):
            quram = ProviderSettings.from_env("QURAM_SSA", "Quram SSA")
            shadow = ProviderSettings.from_env("SHADOW_SSA", "Shadow SSA")
        self.assertEqual("https://quram.example/ocr/passport-overseas", quram.url)
        self.assertEqual("https://auth.example/oauth/token", quram.token_provider.auth_url)
        self.assertEqual("https://shadow.example/ocr/passport-overseas", shadow.url)
        self.assertEqual("image", quram.file_field)
        self.assertEqual({"ssa_mode": "true"}, shadow.form)


if __name__ == "__main__":
    unittest.main()
