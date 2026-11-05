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
    def test_driver_option_presence_distinguishes_false_from_omission_and_legacy_null(self):
        for value, expected in (({}, 'idcard'), ({'ssa_mode': False}, 'idcard'),
                                ({'driver_type': False}, 'driver_license'), ({'driver_type': True}, 'driver_license')):
            for serialized in (value, json.dumps(value)):
                with self.subTest(options=serialized):
                    self.assertEqual(expected, request_document(sample(request_options=serialized))[0])
        for value in (None, '', 'null', '[]', 'broken', {'driver_type': None}, {'driver_type': 'false'}, {'driver_type': 0}):
            with self.subTest(options=value):
                self.assertEqual('idcard_driver', request_document(sample(request_options=value))[0])
        self.assertEqual('passport_overseas', request_document(sample(
            request_path='/api/ocr/passport-overseas', request_options={'driver_type': True}))[0])

    def test_document_profiles_do_not_require_license_fields_on_resident_card(self):
        left, right = records_from_rows([sample(request_options={}), sample(request_options={'driver_type': False})])
        self.assertEqual('idcard', left['document'])
        self.assertNotIn('driver_no', left['fieldKeys'])
        self.assertEqual('driver_license', right['document'])
        self.assertIn('driver_no', right['fieldKeys'])
        self.assertEqual('success', right['shadowState'])
        self.assertFalse(right['shadowAutoConfirm'])

    def test_undistinguished_cards_keep_their_rows_with_a_blank_document_label(self):
        for options in (None, '', 'null', 'invalid', {'driver_type': None}):
            with self.subTest(options=options):
                record = records_from_rows([sample(request_options=options)])[0]
                self.assertEqual('idcard_driver', record['document'])
                self.assertEqual('', record['documentLabel'])
                self.assertEqual('1', record['id'])
                self.assertIn('user_name', record['fields'])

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

    def test_metadata_migrates_from_old_sqlite_and_roundtrips_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'shadow.db'
            with sqlite3.connect(path) as db:
                columns = tuple(COLUMNS) + ('customer_name', 'local_image_path', 'synced_at')
                db.execute('CREATE TABLE shadow_results (' + ','.join(
                    name + (' TEXT PRIMARY KEY' if name == 'id' else ' TEXT') for name in columns) + ')')
            store = LocalStore(path)
            store.upsert_results([sample()])
            self.assertIsNone(store.list_results()[0]['request_options'])
            store.upsert_results([sample(request_options={'driver_type': False}, provider_calls=[call('ORIGINAL')])])
            saved = store.list_results()[0]
            self.assertEqual({'driver_type': False}, json.loads(saved['request_options']))
            self.assertEqual('ORIGINAL', json.loads(saved['provider_calls'])[0]['phase'])
            self.assertEqual('driver_license', records_from_rows([saved])[0]['document'])

    def test_unrequested_license_extras_do_not_block_complete_comparisons(self):
        options = {'driver_type': False, 'serial_mode': False}
        record = records_from_rows([sample(request_options=options)])[0]
        self.assertNotIn('driver_type', record['fieldKeys'])
        self.assertNotIn('serial_no', record['fieldKeys'])
        record = records_from_rows([sample(request_options={**options, 'driver_type': True})])[0]
        self.assertIn('driver_type', record['fieldKeys'])
        record = records_from_rows([sample(request_options=options,
            shadow_result='{"success":true,"data":{"driverType":"SAMPLE"}}')])[0]
        self.assertIn('driver_type', record['fieldKeys'])

    def test_headered_csv_imports_new_metadata_without_changing_legacy_columns(self):
        row = sample(request_options='{"driver_type":false}', provider_calls=json.dumps([call('ORIGINAL')]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sample.csv'
            with path.open('w', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=list(row))
                writer.writeheader()
                writer.writerow(row)
            record = read_rows(path)[0]
            self.assertEqual('driver_license', record['document'])
            self.assertEqual('USEB', record['ekycProvider'])

    def test_source_refresh_preserves_known_metadata_only_for_the_same_request(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / 'shadow.db')
            store.upsert_results([sample(request_options={'driver_type': False}, provider_calls=[call('ORIGINAL')])])
            for missing in (None, '', 'null'):
                store.upsert_results([sample(request_options=missing, provider_calls=missing)])
                self.assertEqual('driver_license', records_from_rows(store.list_results())[0]['document'])
                self.assertTrue(json.loads(store.list_results()[0]['provider_calls']))
            store.upsert_results([sample(request_options={}, provider_calls=[])])
            saved = store.list_results()[0]
            self.assertEqual('idcard', records_from_rows([saved])[0]['document'])
            self.assertEqual([], json.loads(saved['provider_calls']))
            store.upsert_results([sample(transaction_id='another', request_options=None)])
            self.assertIsNone(store.list_results()[0]['request_options'])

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

    def test_source_sync_selects_and_persists_v11_columns_when_available(self):
        source = sample(created_at=datetime(2026, 10, 23, 10), request_options={'driver_type': False},
                        provider_calls=[call('ORIGINAL')])
        cursor = MagicMock()
        def fetchone():
            sql, *params = cursor.execute.call_args.args
            if 'SHOW COLUMNS' in sql:
                name = params[0][0]
                return {'Field': name} if name in ('request_path', 'request_options', 'provider_calls') else None
            return {'sync_until': datetime(2026, 10, 23, 11)}
        def fetchall():
            sql = cursor.execute.call_args.args[0]
            if 'LEFT JOIN `ocr_ssa_shadow_configs`' in sql:
                return []
            self.assertIn('r.request_options', sql)
            self.assertIn('r.provider_calls', sql)
            return [source]
        cursor.fetchone.side_effect = fetchone
        cursor.fetchall.side_effect = fetchall
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value = cursor
        module = types.ModuleType('pymysql')
        module.connect = MagicMock(return_value=connection)
        cursors = types.ModuleType('pymysql.cursors')
        cursors.DictCursor = object
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / 'shadow.db')
            settings = SourceSettings('db', 3306, 'ekyc', 'reader', 'test', initial_since='2026-10-23 00:00:00')
            with patch.dict('sys.modules', {'pymysql': module, 'pymysql.cursors': cursors}):
                self.assertEqual(1, sync_once(store, settings))
            self.assertEqual('driver_license', records_from_rows(store.list_results())[0]['document'])
            self.assertEqual('USEB', records_from_rows(store.list_results())[0]['ekycProvider'])


if __name__ == '__main__':
    unittest.main()
