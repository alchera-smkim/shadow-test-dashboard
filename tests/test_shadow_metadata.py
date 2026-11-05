"""Request options and per-phase call history survive collection and rendering."""
import csv
import io
import json
import sqlite3
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from shadow_app.contracts import request_document
from shadow_app.dashboard.generator import COLUMNS, provider_calls, records_from_rows, read_rows
from shadow_app.database.source_sync import SourceSettings, sync_once
from shadow_app.database.store import LocalStore


def sample(**changes):
    return {**dict.fromkeys(COLUMNS, ''), 'id': '1', 'transaction_id': 'tx', 'attempt_id': 'a',
            'created_at': '2026-10-23 10:00:00', 'requested_operations': 2,
            'request_path': '/api/ocr/idcard-driver', 's3_image_url': 'synthetic/1.svg',
            'ekyc_result': '{"success":true,"data":{"userName":"SAMPLE"}}',
            'shadow_result': '{"result":{"code":"G0001"},"content":{"user_name":"SAMPLE","auto_confirm":false}}',
            **changes}


def call(phase, **changes):
    return {'phase': phase, 'provider': 'USEB', 'endpoint': 'https://lb1.useb.co.kr/ocr/idcard-driver',
            'invoked': True, 'success': True, 'http_status': 200, 'elapsed_ms': 0, **changes}


class ShadowMetadataTest(unittest.TestCase):



    def test_kyc_camel_case_call_metadata_from_csv_keeps_timings_and_actual_providers(self):
        calls = [
            {'phase': 'ORIGINAL', 'invoked': True, 'success': True,
             'endpoint': 'https://ocr-trust-prod.useb.co.kr/ocr/passport-overseas',
             'provider': 'OCR_TRUST', 'elapsedMs': 2071, 'httpStatus': 200},
            {'phase': 'BASELINE_SSA', 'invoked': True, 'success': True,
             'endpoint': 'https://ocr-trust-prod.useb.co.kr/ocr/passport-overseas',
             'provider': 'OCR_TRUST', 'elapsedMs': 1727, 'httpStatus': 200},
            {'phase': 'SHADOW', 'invoked': True, 'success': True,
             'endpoint': 'https://lb1.useb.co.kr/ocr/passport-overseas',
             'provider': 'USEB', 'elapsedMs': 2388, 'httpStatus': 200},
        ]
        stream = io.StringIO()
        csv.writer(stream).writerow([
            json.dumps({'ssa_mode': False, 'is_server_masking': True,
                        'allow_foreign_passport_expiry_date_validation': True}), json.dumps(calls)])
        options, history = next(csv.reader(io.StringIO(stream.getvalue())))
        record = records_from_rows([sample(request_path='/api/ocr/passport-overseas',
                                           request_options=options, provider_calls=history)])[0]
        self.assertEqual('passport_overseas', record['document'])
        self.assertEqual('BASELINE_SSA', record['referencePhase'])
        self.assertEqual('OCR_TRUST', record['ekycProvider'])
        self.assertEqual('USEB', record['shadowProvider'])
        self.assertEqual([2071, 1727, 2388], [c['elapsedMs'] for c in record['providerCalls']])
        self.assertEqual([200, 200, 200], [c['httpStatus'] for c in record['providerCalls']])
        self.assertFalse(record['requestOptions']['ssa_mode'])
        self.assertTrue(record['requestOptions']['is_server_masking'])

    def test_kyc_camel_case_failure_and_skip_metadata(self):
        calls = provider_calls([
            {'phase': 'ORIGINAL', 'invoked': True, 'success': False,
             'elapsedMs': 0, 'httpStatus': 502, 'failureType': 'ProviderReportedFailure'},
            {'phase': 'BASELINE_SSA', 'invoked': False, 'success': None,
             'elapsedMs': None, 'httpStatus': None, 'skipReason': 'ORIGINAL_FAILURE'},
        ])
        self.assertEqual(0, calls[0]['elapsedMs'])
        self.assertEqual(502, calls[0]['httpStatus'])
        self.assertEqual('ProviderReportedFailure', calls[0]['failureType'])
        self.assertIsNone(calls[1]['elapsedMs'])
        self.assertIsNone(calls[1]['httpStatus'])
        self.assertEqual('ORIGINAL_FAILURE', calls[1]['skipReason'])





    def test_reference_tracks_baseline_execution_including_failure(self):
        original = call('ORIGINAL', provider='OCR_TRUST')
        baseline = call('BASELINE_SSA', success=False, http_status=502, failure_type='ProviderReportedFailure')
        shadow = call('SHADOW', provider='OCR_TRUST')
        recorded = records_from_rows([sample(provider_calls=[original, baseline, shadow])])[0]
        self.assertEqual('BASELINE_SSA', recorded['referencePhase'])
        self.assertEqual('USEB', recorded['ekycProvider'])
        self.assertEqual('OCR_TRUST', recorded['shadowProvider'])
        # Call history cannot replace the stored OCR response or SSA verdict.
        self.assertEqual('success', recorded['ekycState'])
        baseline.update(invoked=False, success=None, elapsed_ms=None, skip_reason='ORIGINAL_SSA_ENABLED')
        recorded = records_from_rows([sample(provider_calls=json.dumps([original, baseline, shadow]))])[0]
        self.assertEqual('ORIGINAL', recorded['referencePhase'])
        self.assertEqual('OCR_TRUST', recorded['ekycProvider'])
        self.assertEqual(0, recorded['providerCalls'][0]['elapsedMs'])
        legacy = records_from_rows([sample()])[0]
        self.assertIsNone(legacy['ekycProvider'])
        self.assertIsNone(legacy['referencePhase'])

    def test_call_metadata_rejects_invalid_shapes_and_redacts_endpoint_credentials(self):
        for value in (None, 'null', '{}', 'invalid', [None, {}, {'phase': 'UNKNOWN'}]):
            self.assertEqual([], provider_calls(value))
        parsed = provider_calls([call('ORIGINAL', endpoint='https://user:secret@example.test:8443/ocr/idcard?token=secret#fragment', elapsed_ms=-1),
                                 call('SHADOW', endpoint='javascript:alert(1)', http_status=999)])
        self.assertEqual('https://example.test:8443/ocr/idcard', parsed[0]['endpoint'])
        self.assertIsNone(parsed[0]['elapsedMs'])
        self.assertIsNone(parsed[1]['endpoint'])
        self.assertIsNone(parsed[1]['httpStatus'])



if __name__ == '__main__':
    unittest.main()
