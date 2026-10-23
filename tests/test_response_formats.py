"""Response compatibility across dashboard, SSA backfill, and source refresh."""

import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from shadow_app.backfill_ssa import (
    ProviderRequestError,
    ProviderSettings,
    extract_ssa_fields,
    has_ssa_fields,
    load_candidates,
    merge_ssa_fields,
    process_providers,
)
from shadow_app.dashboard.generator import COLUMNS, records_from_rows, backfill_summary
from shadow_app.database.store import LocalStore


def new_response(**fields):
    return {
        "result": {"code": "G0001", "message": "Success"},
        "content": {
            "mrz1": "SYNTHETIC MRZ ONE", "mrz2": "SYNTHETIC MRZ TWO",
            "gender": "M", "id_type": "3", "user_name": "",
            "birth_date": "19900101", "expiry_date": "20300101",
            "nationality": "TWN", "passport_no": "SAMPLE123",
            "auto_confirm": True, **fields,
        },
    }


def sample_row(ekyc, shadow, created="2026-09-23 09:57:52.035099"):
    return {
        **dict.fromkeys(COLUMNS, ""),
        "id": "1", "transaction_id": "tx", "attempt_id": "attempt",
        "customer_id": "123", "s3_image_url": "shadow/123_tx_attempt.jpg",
        "created_at": created, "requested_operations": "OCR",
        "ekyc_result": json.dumps(ekyc), "shadow_result": json.dumps(shadow),
        "local_image_path": "/synthetic.enc",
    }


class ResponseFormatsTest(unittest.TestCase):
    def provider(self):
        return ProviderSettings("test", "https://test.example/ocr", "image", {},
                                {"ssa_mode": True}, 30, 0, "", None)

    def http_response(self, payload):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = json.dumps(payload).encode()
        return response

    def test_dashboard_accepts_mixed_envelopes_independently_of_timestamp(self):
        modern = new_response(user_name_eng="SAMPLE NAME")
        legacy = {"success": True, "data": modern["content"], "message": "Success"}
        for created in ("2026-09-23 09:57:52.035098", "2026-09-23 09:57:52.035099",
                        "2026-09-23 09:57:52.035100"):
            for ekyc, shadow in ((legacy, modern), (modern, legacy), (modern, modern)):
                with self.subTest(created=created, ekyc=ekyc, shadow=shadow):
                    record = records_from_rows([sample_row(ekyc, shadow, created)])[0]
                    self.assertEqual("success", record["ekycState"])
                    self.assertEqual("success", record["shadowState"])
                    self.assertEqual("Success", record["ekycMessage"])
                    self.assertEqual("Success", record["shadowMessage"])
                    self.assertEqual([], record["mismatches"])
                    for key, values in record["values"].items():
                        expected = modern["content"]["user_name_eng" if key == "user_name" else key]
                        self.assertEqual({"ekyc": expected, "shadow": expected}, values)
                        self.assertTrue(record["fields"][key]["comparable"])
                        self.assertTrue(record["fields"][key]["matched"])
                    self.assertIsNone(record["ssaEkyc"])
                    self.assertIsNone(record["ssaShadow"])

    def test_dashboard_selects_populated_name_for_display_and_comparison(self):
        cases = (
            ({"user_name": "", "user_name_eng": "SAMPLE NAME"}, "SAMPLE NAME"),
            ({"user_name": None, "user_name_eng": "SAMPLE NAME"}, "SAMPLE NAME"),
            ({"user_name": " \t\n", "user_name_eng": "SAMPLE NAME"}, "SAMPLE NAME"),
            ({"user_name_eng": "SAMPLE NAME"}, "SAMPLE NAME"),
            ({"userName": "", "userNameEng": "SAMPLE NAME"}, "SAMPLE NAME"),
            ({"user_name": "", "userName": "SAMPLE NAME", "user_name_eng": "OTHER"}, "SAMPLE NAME"),
            ({"user_name": "SAMPLE NAME", "user_name_eng": "OTHER"}, "SAMPLE NAME"),
            ({"userName": "SAMPLE NAME", "userNameEng": "OTHER"}, "SAMPLE NAME"),
            ({"user_name_eng": " sample  name "}, " sample  name "),
            ({"user_name": "SAMPLE NAME"}, "SAMPLE NAME"),
            ({"user_name": "", "user_name_eng": " \t"}, None),
            ({"user_name": None, "user_name_eng": None}, None),
            ({}, None),
        )
        reference = {"success": True, "data": {
            "userName": "SAMPLE NAME", "passportNo": "SAMPLE123",
        }}
        for names, expected in cases:
            data = {"passport_no": "SAMPLE123", **names}
            for response in ({"success": True, "data": data},
                             {"result": {"code": "G0001", "message": "Success"}, "content": data}):
                for side in ("ekyc", "shadow"):
                    with self.subTest(names=names, response=response, side=side):
                        pair = (response, reference) if side == "ekyc" else (reference, response)
                        record = records_from_rows([sample_row(*pair)])[0]
                        self.assertEqual(expected, record["values"]["user_name"][side])
                        self.assertEqual(expected is not None, record["fields"]["user_name"]["comparable"])
                        self.assertEqual(expected is not None, record["fields"]["user_name"]["matched"])
                        self.assertEqual(expected is None, "user_name" in record["mismatches"])

    def test_dashboard_compares_different_english_names(self):
        record = records_from_rows([sample_row(
            new_response(user_name_eng="SAMPLE NAME"),
            new_response(user_name_eng="OTHER NAME"),
        )])[0]
        self.assertEqual({"ekyc": "SAMPLE NAME", "shadow": "OTHER NAME"},
                         record["values"]["user_name"])
        self.assertTrue(record["fields"]["user_name"]["comparable"])
        self.assertFalse(record["fields"]["user_name"]["matched"])
        self.assertEqual(["user_name"], record["mismatches"])

    def test_id_type_is_compared_across_formats_and_aliases(self):
        for fields, expected, matched in (
            ({"id_type": "3"}, "3", True), ({"idType": 3}, 3, True),
            ({"idType": " 3 "}, " 3 ", True), ({"idType": 4}, 4, False),
            ({"id_type": "", "idType": "4"}, "4", False),
            ({"idType": None, "id_type": "3"}, "3", True),
            ({"id_type": " \t"}, None, False), ({"id_type": None}, None, False),
            ({}, None, False), ({"id_type": 0}, 0, False),
        ):
            modern = new_response(user_name_eng="SAMPLE NAME")
            modern["content"].pop("id_type")
            modern["content"].update(fields)
            legacy = {"success": True, "data": {**modern["content"], "id_type": "3", "idType": "3"}}
            for ekyc, shadow, expected_values in ((legacy, modern, ("3", expected)),
                                                  (modern, legacy, (expected, "3"))):
                with self.subTest(fields=fields, expected_values=expected_values):
                    record = records_from_rows([sample_row(ekyc, shadow)])[0]
                    self.assertEqual(dict(zip(("ekyc", "shadow"), expected_values)),
                                     record["values"]["id_type"])
                    self.assertEqual(9, len(record["fields"]))
                    self.assertEqual({"comparable": expected is not None,
                                      "matched": matched, "mismatched": not matched},
                                     record["fields"]["id_type"])
                    self.assertEqual([] if matched else ["id_type"], record["mismatches"])
                    self.assertTrue(all(field["matched"] for key, field in record["fields"].items()
                                        if key != "id_type"))

    def test_missing_id_types_are_not_compared(self):
        for fields in ({}, {"id_type": None}, {"idType": ""}, {"id_type": " \t"}):
            with self.subTest(fields=fields):
                record = records_from_rows([sample_row(
                    {"success": True, "data": {"passportNo": "SAMPLE123", **fields}},
                    new_response(id_type=None),
                )])[0]
                self.assertEqual({"ekyc": None, "shadow": None}, record["values"]["id_type"])
                self.assertEqual({"comparable": False, "matched": False, "mismatched": False},
                                 record["fields"]["id_type"])
                self.assertNotIn("id_type", record["mismatches"])

    def test_dashboard_compares_new_content_with_legacy_camel_case(self):
        row = sample_row({"success": True, "data": {
            "passportNo": "DIFFERENT", "userName": "SAMPLE NAME",
            "birthDate": "19900101", "idReal": True, "idConfidence": 0.9,
        }}, new_response(id_Real=False, id_confidence=0))
        record = records_from_rows([row])[0]
        self.assertTrue(record["fields"]["birth_date"]["matched"])
        self.assertIn("passport_no", record["mismatches"])
        self.assertIn("user_name", record["mismatches"])
        self.assertIs(True, record["ssaEkyc"])
        self.assertIs(False, record["ssaShadow"])
        self.assertEqual(0, record["ssaConfidenceShadow"])

    def test_dashboard_reads_new_failure_metadata_and_handles_invalid_content(self):
        for content in (None, [], "invalid", {}):
            with self.subTest(content=content):
                failed = {"result": {"code": "E0001", "message": "Invalid image"},
                          "content": content}
                record = records_from_rows([sample_row(failed, new_response())])[0]
                self.assertEqual("failure", record["ekycState"])
                self.assertEqual("E0001", record["ekycError"])
                self.assertEqual("Invalid image", record["ekycMessage"])
                self.assertEqual([], record["mismatches"])
                self.assertIsNone(record["values"]["passport_no"]["ekyc"])
        for code in (None, "", 123):
            record = records_from_rows([sample_row(
                {"result": {"code": code}, "content": {}}, new_response()
            )])[0]
            self.assertEqual("unknown", record["ekycState"])

    def test_extracts_new_ssa_content_inside_existing_wrappers(self):
        for real_key, confidence_key in (("id_Real", "id_confidence"),
                                         ("id_real", "id_confidence"),
                                         ("idReal", "idConfidence")):
            payload = new_response(**{real_key: False, confidence_key: 0})
            for wrapped in (payload, {"response": payload}, {"result": payload}):
                self.assertEqual((False, 0), extract_ssa_fields(wrapped))
            self.assertTrue(has_ssa_fields(payload))
        self.assertFalse(has_ssa_fields(new_response()))

    def test_merge_preserves_new_envelope_and_does_not_mutate_input(self):
        original = new_response(id_Real=True, id_real=True, idReal=True,
                                idConfidence=1, id_confidence=1)
        before = copy.deepcopy(original)
        merged = json.loads(merge_ssa_fields(original, False, 0))
        self.assertEqual(before, original)
        self.assertEqual(new_response(id_real=False, id_confidence=0), merged)
        self.assertTrue(has_ssa_fields(merged))
        for content in (None, []):
            merged = json.loads(merge_ssa_fields(
                {"result": original["result"], "content": content}, True, 0.8
            ))
            self.assertEqual({"id_real": True, "id_confidence": 0.8}, merged["content"])
            self.assertNotIn("data", merged)

    def test_new_provider_rejection_and_ocr_only_success_do_not_save_ssa(self):
        rejected = new_response(id_real=True, id_confidence=0.9)
        rejected["result"] = {"code": "E0001", "message": "SSA failed"}
        for payload, error in ((rejected, "provider_rejected"),
                               ({"response": rejected}, "provider_rejected"),
                               (new_response(), "missing_ssa_fields")):
            events = []
            with patch("urllib.request.urlopen", return_value=self.http_response(payload)):
                with self.assertRaises(ProviderRequestError):
                    self.provider().request(b"image", "sample.jpg", {}, events.append)
            self.assertEqual(error, events[0]["error_type"])
            self.assertEqual("failed", events[0]["status"])
            self.assertNotIn("ssa", events[0])
            self.assertNotIn("SAMPLE123", json.dumps(events))
            if payload is rejected:
                row = sample_row(new_response(), new_response())
                row["ssa_backfill"] = {"quram": events[0]}
                summary = backfill_summary(row["ssa_backfill"])["quram"]
                self.assertNotIn("ssaBackfill", records_from_rows([row])[0])
                self.assertEqual("E0001", summary["code"])
                self.assertEqual("SSA failed", summary["message"])

    @patch.dict("os.environ", {"SHADOW_BACKFILL_LEGACY_UNTIL": "2026-09-24"})
    def test_backfill_new_responses_survive_sync_and_skip_completed_providers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "shadow.db"
            store = LocalStore(path)
            row = sample_row(new_response(id_type="4"), {"success": True, "data": {"passportNo": "OLD"}})
            store.upsert_results([row])
            store.replace_image_paths({"1": row["local_image_path"]})
            self.assertEqual(1, len(load_candidates(path, (), "", "", None, False, True)))
            with patch("urllib.request.urlopen", side_effect=[
                self.http_response(new_response(id_type="4", id_Real=False, id_confidence=0)),
                self.http_response(new_response(id_type="4", idReal=True, idConfidence=0.8)),
            ]):
                audit = io.StringIO()
                statuses = process_providers(
                    row, b"image", {"quram": self.provider(), "shadow": self.provider()},
                    path, audit, "run1", True, False,
                )
            self.assertEqual({"quram": "succeeded", "shadow": "succeeded"}, statuses)
            self.assertNotIn("SAMPLE123", audit.getvalue())
            saved = store.list_results()[0]
            self.assertEqual(new_response(id_type="4", id_real=False, id_confidence=0),
                             json.loads(saved["ekyc_result"]))
            shadow_data = json.loads(saved["shadow_result"])["data"]
            self.assertEqual("OLD", shadow_data["passportNo"])
            self.assertNotIn("passport_no", shadow_data)
            self.assertEqual("SYNTHETIC MRZ ONE", shadow_data["mrz1"])
            self.assertTrue(shadow_data["id_real"])
            self.assertEqual(0.8, shadow_data["id_confidence"])


            # A later source sync may change both OCR fields and the response envelope.
            incoming = sample_row(new_response(id_type="4", passport_no="UPDATED"), new_response(id_type="4"))
            store.upsert_results([incoming])
            saved = store.list_results()[0]
            self.assertEqual(new_response(id_type="4", passport_no="UPDATED", id_real=False, id_confidence=0),
                             json.loads(saved["ekyc_result"]))
            self.assertEqual(new_response(id_type="4", id_real=True, id_confidence=0.8),
                             json.loads(saved["shadow_result"]))
            record = records_from_rows([saved])[0]
            self.assertIs(False, record["ssaEkyc"])
            self.assertIs(True, record["ssaShadow"])
            self.assertEqual("UPDATED", record["values"]["passport_no"]["ekyc"])
            self.assertNotIn("ssaBackfill", record)
            self.assertNotIn("ssaSources", record)
            self.assertEqual([], load_candidates(path, (), "", "", None, False, True))
            self.assertEqual(1, len(load_candidates(path, (), "", "", None, True, True)))
            with patch("urllib.request.urlopen") as http:
                statuses = process_providers(
                    saved, b"image", {"quram": self.provider(), "shadow": self.provider()},
                    path, io.StringIO(), "run2", True, False,
                )
            http.assert_not_called()
            self.assertEqual({"quram": "skipped_existing", "shadow": "skipped_existing"}, statuses)


if __name__ == "__main__":
    unittest.main()
