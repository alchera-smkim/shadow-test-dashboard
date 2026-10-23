import json
import unittest
from shadow_app.dashboard.generator import COLUMNS, records_from_rows


class DashboardErrorDisplayTest(unittest.TestCase):
    def record(self, response, errors='[]'):
        return records_from_rows([{**dict.fromkeys(COLUMNS, ''),
            'id': '1', 'requested_operations': 'OCR',
            'shadow_result': json.dumps(response) if response is not None else None,
            'error_details': errors}])[0]

    def test_problem_json_preserves_http_code_and_detail(self):
        r = self.record({'type': 'about:blank', 'title': 'Not Found',
            'detail': 'Resource not found', 'status': 404,
            'content': {'code': 'C0001'}, 'instance': '/ocr/idcard-driver'})
        self.assertEqual('failure', r['shadowState'])
        self.assertEqual((404, 'C0001', 'Resource not found'),
                         (r['shadowHttp'], r['shadowError'], r['shadowMessage']))

    def test_raw_error_and_null_transport_error(self):
        for status in (502, 503):
            r = self.record({'shadow_http_status': status, 'shadow_raw_body': f'error code: {status}\n'})
            self.assertEqual('failure', r['shadowState'])
            self.assertEqual(f'error code: {status}\n', r['shadowRawBody'])
        r = self.record(None, '[{"stage":"SHADOW_PROVIDER","type":"WebClientRequestException"}]')
        self.assertEqual('failure', r['shadowState'])
        self.assertIsNone(r['shadowRawBody'])
        self.assertEqual('WebClientRequestException', r['failureDetails'][0]['type'])
