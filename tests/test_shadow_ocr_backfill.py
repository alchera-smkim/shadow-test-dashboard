import json
import unittest
import tempfile
from pathlib import Path
from shadow_app.database.store import LocalStore

from shadow_app.backfill_shadow_ocr import repair_result, repaired_errors
from shadow_app.backfill_ssa import merge_ssa_fields


class ShadowOcrBackfillTest(unittest.TestCase):
    def test_success_fills_missing_aliases_preserving_existing_ssa_names_and_fields(self):
        original = {'success': True, 'data': {'id_real': False, 'id_confidence': 0,
                     'user_name_eng': 'EXISTING', 'passportNo': 'OLD', 'mrz1': ' '}}
        response = {'result': {'code': 'G0001'}, 'content': {'id_real': True,
                    'passport_no': 'NEW', 'mrz1': 'MRZ', 'birth_date': '20000101',
                    'userNameEng': 'REPLACEMENT', 'nationality': None}}
        saved, fields = repair_result(json.dumps(original), response)
        data = json.loads(saved)['data']
        self.assertEqual('OLD', data['passportNo'])
        self.assertNotIn('passport_no', data)
        self.assertEqual('EXISTING', data['user_name_eng'])
        self.assertFalse(data['id_real'])
        self.assertEqual(0, data['id_confidence'])
        self.assertEqual('MRZ', data['mrz1'])
        self.assertEqual(['mrz1', 'birth_date'], fields)
        self.assertNotIn('nationality', data)

    def test_ssa_merge_also_fills_ocr_without_changing_failure_metadata(self):
        original = {'success': False, 'message': 'original failure', 'data': {'passportNo': 'OLD'}}
        payload = {'success': True, 'data': {'passport_no': 'NEW', 'mrz2': 'MRZ'}}
        saved = json.loads(merge_ssa_fields(json.dumps(original), True, .99, payload))
        self.assertFalse(saved['success'])
        self.assertEqual('original failure', saved['message'])
        self.assertEqual('OLD', saved['data']['passportNo'])
        self.assertEqual('MRZ', saved['data']['mrz2'])
        self.assertTrue(saved['data']['id_real'])

    def test_sync_preserves_missing_ocr_but_accepts_new_source_values(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / 'shadow.db')
            row = {'id': '1', 'transaction_id': 'tx', 'attempt_id': 'a', 'created_at': '2026-09-22 00:00:00',
                   'shadow_result': json.dumps({'success': True, 'data': {'mrz1': 'REPAIRED', 'passport_no': 'OLD'}})}
            store.upsert_results([row])
            store.upsert_results([{**row, 'shadow_result': json.dumps({'success': True, 'data': {'passportNo': 'SOURCE'}})}])
            data = json.loads(store.list_results()[0]['shadow_result'])['data']
            self.assertEqual('REPAIRED', data['mrz1'])
            self.assertEqual('SOURCE', data['passportNo'])
            self.assertNotIn('passport_no', data)
            store.upsert_results([{**row, 'attempt_id': 'other', 'shadow_result': '{}'}])
            self.assertNotIn('mrz1', json.loads(store.list_results()[0]['shadow_result']).get('data', {}))

    def test_rejected_or_ssa_only_response_cannot_repair_ocr(self):
        for payload in ({'success': False, 'data': {'mrz1': 'MRZ'}},
                        {'success': True, 'data': {'id_real': True}}):
            with self.assertRaises(ValueError):
                repair_result('{}', payload)

    def test_only_recovered_shadow_stage_is_removed(self):
        errors = [{'stage': 'SHADOW_PROVIDER', 'type': 'Transport'}, {'stage': 'EKYC_PROVIDER', 'type': 'Other'}]
        self.assertEqual([errors[1]], json.loads(repaired_errors(json.dumps(errors))))
