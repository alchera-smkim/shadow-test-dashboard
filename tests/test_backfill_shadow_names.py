"""One-off name backfill selection, real SQLite writes, and mocked Shadow HTTP."""
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from shadow_app.backfill_shadow_names import (
    ShadowNameProvider, load_candidates, main, process_row, save_names, shadow_provider,
)
from shadow_app.backfill_ssa import ProviderRequestError, update_local_results
from shadow_app.database.store import LocalStore
from shadow_app.responses import response_data


def modern(**fields):
    return {"result": {"code": "G0001", "message": "Success"}, "content": {
        "passport_no": "ORIGINAL", "user_name": "", "id_real": False,
        "id_confidence": 0, **fields,
    }}


class ShadowNameBackfillTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "shadow.db"
        self.store = LocalStore(self.path)
        self.image = self.root / "test.enc"
        key = "a" * 32
        iv = b"i" * 16
        self.image.write_bytes(iv + AES.new(key.encode(), AES.MODE_CBC, iv).encrypt(
            pad(b"\xff\xd8\xffsynthetic-image", AES.block_size)))
        env = patch.dict(os.environ, {"DB_HEX_SECRET_KEY": key}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def row(self, row_id="1", result=None, **fields):
        return {"id": row_id, "transaction_id": f"tx-{row_id}", "attempt_id": "a",
                "s3_image_url": f"shadow/1_tx-{row_id}_a.jpg", "customer_id": "1",
                "created_at": "2026-09-23 10:00:00", "requested_operations": "OCR_SSA",
                "ekyc_result": '{"success":true,"data":{"userName":"EKYC ORIGINAL","idType":"4"}}',
                "shadow_result": json.dumps(result if result is not None else modern()),
                "error_details": "original error details", "shadow_provider_elapsed_ms": 123,
                "local_image_path": str(self.image), **fields}

    def put(self, rows):
        self.store.upsert_results(rows)
        self.store.replace_image_paths({r["id"]: r["local_image_path"] for r in rows
                                        if r.get("local_image_path")})

    def provider(self):
        return ShadowNameProvider("Shadow", "https://shadow.example/ocr/passport-overseas",
                                  "image", {}, {"ssa_mode": True}, 30, 0, "", None)

    def http_response(self, payload):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = json.dumps(payload).encode()
        return response

    def run_main(self, *args):
        with patch("sys.argv", ["backfill_shadow_names", "--env-file", str(self.root / "absent.env"),
                                 "--local-db", str(self.path), *args]), contextlib.redirect_stdout(io.StringIO()) as out:
            code = main()
        return code, out.getvalue()

    def test_candidates_require_success_missing_names_and_image_and_filter_before_limit(self):
        rows = [
            self.row("01", modern(user_name_eng="ALREADY NAMED")),
            self.row("02", modern(userName="ALREADY NAMED")),
            self.row("03", modern(userNameEng="ALREADY NAMED")),
            self.row("04", {"result": {"code": "E0001"}, "content": {}}),
            self.row("05", {"data": {}}),
            self.row("06", modern(), local_image_path=None),
            self.row("07", shadow_result="not-json"),
            self.row("08", modern(user_name=None, user_name_eng=" \t"), customer_id="2"),
            self.row("09", {"success": True, "data": {"userName": "", "userNameEng": None}}),
            self.row("10", modern(user_name="EXISTING")),
        ]
        self.put(rows)
        self.store.replace_configs([{"customer_id": "2", "enabled": 1}])
        self.assertEqual(["08", "09"], [r["id"] for r in load_candidates(self.path)])
        self.assertEqual(["08"], [r["id"] for r in load_candidates(self.path, limit=1)])
        self.assertEqual(["09"], [r["id"] for r in load_candidates(self.path, customer_ids=("1",))])
        self.assertEqual([], load_candidates(self.path, until="2026-09-23 10:00:00"))
        self.assertEqual(2, len(load_candidates(self.path, since="2026-09-23 10:00:00")))
        self.assertEqual(["09"], [r["id"] for r in load_candidates(self.path, row_id="09")])

    def test_default_command_only_lists_without_initializing_writing_or_calling_api(self):
        self.put([self.row()])
        with self.store.connect() as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.close()
        before = self.path.read_bytes()
        with patch("urllib.request.urlopen") as http, \
                patch("shadow_app.backfill_shadow_names.LocalStore") as store, \
                patch("shadow_app.backfill_shadow_names.decrypt_image") as decrypt:
            code, output = self.run_main("--limit", "1")
        self.assertEqual(0, code)
        self.assertEqual({"mode": "list_only", "candidates": 1, "ids": ["1"]}, json.loads(output))
        self.assertEqual(before, self.path.read_bytes())
        http.assert_not_called()
        store.assert_not_called()
        decrypt.assert_not_called()

    def test_provider_preserves_shadow_settings_and_extracts_only_names(self):
        with patch.dict(os.environ, {"SHADOW_SSA_URL": "https://shadow.example/ocr",
                                    "SHADOW_SSA_FORM_JSON": '{"ssa_mode":true,"extract_face":false}'}):
            provider = shadow_provider()
        self.assertIsInstance(provider, ShadowNameProvider)
        self.assertIsNone(provider.token_provider)
        self.assertEqual({"ssa_mode": False, "extract_face": False}, provider.form)
        events = []
        payload = {"result": {"code": "G0001"}, "content": {"user_name_eng": "SECRET NAME"}}
        with patch("urllib.request.urlopen", return_value=self.http_response(payload)) as http:
            names = provider.request(b"image", "1.jpg", {}, events.append)
        self.assertEqual({"user_name_eng": "SECRET NAME"}, names)
        self.assertEqual("https://shadow.example/ocr", http.call_args.args[0].full_url)
        parts = events[0]["request"]["parts"]
        self.assertEqual("false", next(p["value"] for p in parts if p["name"] == "ssa_mode"))
        self.assertNotIn("SECRET NAME", json.dumps(events))
        self.assertNotIn("ssa", events[0])

    def test_apply_saves_names_only_and_rerun_skips_completed_rows(self):
        original = self.row()
        self.put([original])
        reply = modern(user_name_eng="NEW NAME", passport_no="CHANGED", id_real=True, id_confidence=1)
        audit = self.root / "names.jsonl"
        with patch.dict(os.environ, {"SHADOW_SSA_URL": self.provider().url}), \
                patch("urllib.request.urlopen", return_value=self.http_response(reply)) as http:
            code, output = self.run_main("--apply", "--audit-file", str(audit))
            self.assertEqual(0, code)
            self.assertEqual(1, json.loads(output.splitlines()[-1])["saved"])
            self.assertEqual(1, http.call_count)
            saved = self.store.list_results()[0]
            self.assertEqual(modern(user_name_eng="NEW NAME"), json.loads(saved["shadow_result"]))
            for key in ("ekyc_result", "error_details", "shadow_provider_elapsed_ms"):
                self.assertEqual(original[key], saved[key])
            self.run_main("--apply", "--audit-file", str(audit))
            self.assertEqual(1, http.call_count)
        self.assertNotIn("NEW NAME", audit.read_text())
        self.assertNotIn("CHANGED", audit.read_text())

    def test_legacy_envelope_and_names_survive_sync_alongside_ssa_overrides(self):
        original = self.row(result={"success": True, "data": {"userName": "", "passportNo": "OLD"}})
        self.put([original])
        self.assertTrue(save_names(self.store, original, {"user_name_eng": "FILLED"}))
        saved = json.loads(self.store.list_results()[0]["shadow_result"])
        self.assertNotIn("content", saved)
        self.assertEqual("FILLED", saved["data"]["user_name_eng"])
        update_local_results(self.path, "1", None, (True, 0.9))
        incoming = self.row(result=modern(passport_no="LATEST"))
        self.store.upsert_results([incoming])
        data = response_data(json.loads(self.store.list_results()[0]["shadow_result"]))
        self.assertEqual(("FILLED", "LATEST", True, 0.9),
                         (data["user_name_eng"], data["passport_no"], data["id_real"], data["id_confidence"]))
        self.store.upsert_results([self.row(result=modern(user_name_eng="SOURCE NAME"))])
        self.assertEqual("SOURCE NAME", response_data(json.loads(
            self.store.list_results()[0]["shadow_result"]))["user_name_eng"])
        self.store.upsert_results([self.row(attempt_id="different")])
        self.assertNotIn("user_name_eng", response_data(json.loads(self.store.list_results()[0]["shadow_result"])))

    def test_save_rechecks_concurrent_name_and_preserves_concurrent_other_fields(self):
        original = self.row()
        self.put([original])
        updated = self.row(result=modern(passport_no="LATEST", id_real=True))
        self.store.upsert_results([updated])
        self.assertTrue(save_names(self.store, original, {"user_name_eng": "FILLED"}))
        saved = json.loads(self.store.list_results()[0]["shadow_result"])
        self.assertEqual(modern(passport_no="LATEST", id_real=True, user_name_eng="FILLED"), saved)
        self.assertFalse(save_names(self.store, original, {"user_name": "OVERWRITE"}))
        with patch("urllib.request.urlopen") as http:
            status = process_row(self.store, original, self.provider(), io.StringIO(), "run", 1024)
        self.assertEqual("skipped_changed", status)
        http.assert_not_called()

    def test_empty_failed_or_unknown_responses_never_write(self):
        original = self.row()
        self.put([original])
        for payload in (modern(), {"success": False, "data": {"user_name": "SECRET"}},
                        {"content": {"user_name_eng": "SECRET"}},
                        {"result": {"code": "E0001", "message": "SECRET"}, "content": {}}):
            with self.subTest(payload=payload):
                audit = io.StringIO()
                with patch("urllib.request.urlopen", return_value=self.http_response(payload)):
                    status = process_row(self.store, original, self.provider(), audit, "run", 1024)
                self.assertEqual("failed", status)
                self.assertEqual(original["shadow_result"], self.store.list_results()[0]["shadow_result"])
                self.assertNotIn("SECRET", audit.getvalue())

    def test_image_failure_does_not_block_later_row(self):
        self.put([self.row("1", local_image_path=str(self.root / "missing.enc")), self.row("2")])
        with patch.dict(os.environ, {"SHADOW_SSA_URL": self.provider().url}), \
                patch("urllib.request.urlopen", return_value=self.http_response(modern(user_name_eng="FILLED"))) as http:
            code, output = self.run_main("--apply", "--delay", "0", "--audit-file", str(self.root / "audit.jsonl"))
        self.assertEqual(1, code)
        self.assertEqual(1, http.call_count)
        summary = json.loads(output.splitlines()[-1])
        self.assertEqual((1, 1), (summary["saved"], summary["failed"]))

    def test_failed_override_insert_rolls_back_name_update(self):
        original = self.row()
        self.put([original])
        with self.store.connect() as db:
            db.execute("CREATE TRIGGER reject_names BEFORE INSERT ON shadow_name_backfills "
                       "BEGIN SELECT RAISE(ABORT, 'test'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            save_names(self.store, original, {"user_name_eng": "FILLED"})
        self.assertEqual(original["shadow_result"], self.store.list_results()[0]["shadow_result"])


if __name__ == "__main__":
    unittest.main()
