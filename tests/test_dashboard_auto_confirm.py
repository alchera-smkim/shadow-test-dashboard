import json
import unittest

from shadow_app.dashboard.generator import COLUMNS, records_from_rows


class DashboardAutoConfirmTest(unittest.TestCase):
    def record(self, response):
        row = dict.fromkeys(COLUMNS, "")
        row.update(id="auto-confirm-example", requested_operations="OCR",
                   shadow_result=json.dumps(response), error_details="[]")
        return records_from_rows([row])[0]

    def test_boolean_is_preserved_without_changing_request_success(self):
        for flag in (False, True):
            for envelope in ("content", "data"):
                with self.subTest(flag=flag, envelope=envelope):
                    response = {envelope: {"auto_confirm": flag}}
                    if envelope == "content":
                        response["result"] = {"code": "G0001", "message": "Success"}
                    else:
                        response["success"] = True
                    record = self.record(response)
                    self.assertIs(flag, record["shadowAutoConfirm"])
                    self.assertEqual("success", record["shadowState"])

    def test_missing_or_non_boolean_is_unknown(self):
        for data in ({}, {"auto_confirm": None}, {"auto_confirm": "false"},
                     {"auto_confirm": "true"}, {"auto_confirm": 0},
                     {"auto_confirm": 1}):
            with self.subTest(data=data):
                record = self.record({"result": {"code": "G0001"}, "content": data})
                self.assertIsNone(record["shadowAutoConfirm"])
                self.assertEqual("success", record["shadowState"])

    def test_transport_error_does_not_become_auto_confirm_false(self):
        record = self.record({"shadow_http_status": 502,
                              "shadow_raw_body": "error code: 502\n"})
        self.assertIsNone(record["shadowAutoConfirm"])
        self.assertEqual("failure", record["shadowState"])


if __name__ == "__main__":
    unittest.main()
