"""Scoped document/operation contracts and migration/repair regression tests."""
import copy
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shadow_app.contracts import DOCUMENTS, REQUEST_DOCUMENT_LABELS, document, request_document, operation, overseas_backfill_allowed
from shadow_app.dashboard.generator import COLUMNS, records_from_rows, render
from shadow_app.dashboard.preview_samples import sample_rows, sample_configs
from shadow_app.database.store import LocalStore
from shadow_app.backfill_ssa import load_candidates, process_providers, ProviderSettings, provider_skip_reason, update_local_results
from shadow_app.backfill_shadow_names import load_candidates as name_candidates


def row(doc_code='4', op=2, **extras):
    fields = {'id_type': doc_code, 'user_name': 'SAMPLE', 'passport_no': 'SAMPLE000'}
    return {**dict.fromkeys(COLUMNS, ''), 'id': '1', 'transaction_id': 'tx', 'attempt_id': 'a',
            'customer_id': '1', 'requested_operations': op, 'created_at': '2026-10-06 10:00:00',
            's3_image_url': 'shadow/1_tx_a.jpg', 'request_path': '/api/ocr/passport-overseas', 'ekyc_result': json.dumps({'success': True, 'data': fields}),
            'shadow_result': json.dumps({'result': {'code': 'G0001'}, 'content': {**fields, 'auto_confirm': True}}),
            **extras}


class ScopedShadowTest(unittest.TestCase):
    def test_image_reconstruction_has_explicit_provenance(self):
        record = records_from_rows([row(id='image-backfill:sample')])[0]
        self.assertEqual('image_backfill', record['resultSource'])
        self.assertEqual('collected', records_from_rows([row()])[0]['resultSource'])

    def test_operation_zero_is_ocr_and_legacy_values_are_supported(self):
        for values, expected in (((0, '0', 'OCR'), 'OCR'), ((1, '1', 'SSA'), 'SSA'),
                                 ((2, '2', 'OCR_SSA'), 'OCR_SSA'), ((None, '', 9, True), 'UNKNOWN')):
            for value in values:
                self.assertEqual(expected, operation(value))

    def test_ssa_only_keeps_raw_fields_but_excludes_ocr_comparisons(self):
        source = row(op=1)
        payload = json.loads(source['shadow_result'])
        payload['content']['user_name'] = 'DIFFERENT'
        source['shadow_result'] = json.dumps(payload)
        record = records_from_rows([source])[0]
        self.assertTrue(record['ssaSelected'])
        self.assertFalse(record['ocrSelected'])
        self.assertEqual('DIFFERENT', record['values']['user_name']['shadow'])
        self.assertEqual([], record['mismatches'])
        self.assertTrue(all(not f['comparable'] for f in record['fields'].values()))

    def test_all_request_groups_and_allowed_operations_have_their_own_fields(self):
        records = records_from_rows(sample_rows())
        for doc in REQUEST_DOCUMENT_LABELS:
            selected = [r for r in records if r['document'] == doc]
            self.assertTrue(selected, doc)
            operations = {r['operation'] for r in selected}
            self.assertEqual({'OCR'} if doc in ('alien_back', 'idcard_driver') else {'OCR', 'SSA', 'OCR_SSA'}, operations)
        idcard = next(r for r in records if r['id'] == '1')
        self.assertIn('jumin_no1', idcard['fields'])
        self.assertNotIn('passport_no', idcard['fields'])
        driver = next(r for r in records if r['id'] == '13')
        self.assertIn('driver_no', driver['fields'])
        self.assertEqual('idcard', idcard['document'])
        self.assertEqual('driver_license', driver['document'])
        self.assertNotIn('driver_no', idcard['fields'])
        alien = next(r for r in records if r['document'] == 'alien')
        self.assertIn('visa', alien['fields'])

    def test_document_uses_ekyc_and_does_not_guess_passport_from_shadow(self):
        source = row()
        left, right = json.loads(source['ekyc_result']), json.loads(source['shadow_result'])
        right['content']['id_type'] = '3'
        self.assertEqual(('passport_overseas', 'eKYC id_type'), document(left, right))
        self.assertEqual('unknown', document({}, right)[0])
        self.assertEqual('unknown', document({}, {})[0])

    def test_dashboard_uses_request_document_even_when_ocr_prediction_is_different(self):
        source = row('1', document_type='passport_overseas', request_path='/api/ocr/passport-overseas')
        self.assertEqual('passport_overseas', records_from_rows([source])[0]['document'])
        source.pop('document_type')
        self.assertEqual('passport_overseas', records_from_rows([source])[0]['document'])
        source.pop('request_path')
        self.assertEqual('unknown', records_from_rows([source])[0]['document'])
        self.assertEqual('idcard_driver', request_document({'request_path':'/ocr/idcard-driver'})[0])
        self.assertEqual('idcard_driver', request_document({'request_path':'/ocr/idcard-driver', 'document_type':'DRIVER_LICENSE'})[0])
        self.assertEqual('passport', request_document({'request_path':'/ocr/passport', 'document_type':'alien'})[0])

    def test_request_paths_classify_even_when_ocr_is_unrecognized(self):
        paths = {'idcard_driver': '/api/ocr/idcard-driver', 'passport': '/api/ocr/passport',
                 'passport_overseas': '/api/ocr/passport-overseas',
                 'alien': '/api/ocr/alien', 'alien_back': '/api/ocr/alien-back'}
        for doc, path in paths.items():
            source = row(ekyc_result='{"success":false,"data":{}}', request_path=path,
                         document_type='deliberately_wrong')
            record = records_from_rows([source])[0]
            self.assertEqual(doc, record['document'])
            self.assertEqual(REQUEST_DOCUMENT_LABELS[doc], record['documentLabel'])
            self.assertEqual(path, record['requestPath'])
            self.assertEqual('failure', record['ekycState'])
            self.assertEqual([], record['mismatches'])
        self.assertEqual('idcard_driver', request_document({'request_path': '/api/ocr/idcard-driver/?ssa_mode=true'})[0])
        for path in (None, '', '/api/ocr/unsupported'):
            self.assertEqual('unknown', request_document({'request_path': path, 'document_type': 'passport'})[0])

    def test_shared_group_keeps_resident_card_complete_without_license_fields(self):
        resident, driver = records_from_rows([sample_rows()[0], sample_rows()[12]])
        self.assertTrue(all(f['comparable'] and f['matched'] for f in resident['fields'].values()))
        self.assertNotIn('driver_no', resident['fieldKeys'])
        self.assertTrue(all(f['comparable'] and f['matched'] for f in driver['fields'].values()))
        self.assertIn('driver_no', driver['fieldKeys'])
        source = sample_rows()[12]
        payload = json.loads(source['shadow_result'])
        payload['content'].pop('driver_no')
        source['shadow_result'] = json.dumps(payload)
        self.assertIn('driver_no', records_from_rows([source])[0]['mismatches'])

    def test_alien_back_array_order_and_missing_items_are_comparable_explicitly(self):
        fields = {'serial_no': 'SAMPLE', 'permission_date': ['20240101', '20250101'], 'expiry_date': ['20250101', '20260101']}
        source = row(op=0, request_path='/api/ocr/alien-back', ekyc_result=json.dumps({'success': True, 'data': fields}),
                     shadow_result=json.dumps({'success': True, 'data': {**fields, 'permission_date': list(reversed(fields['permission_date']))}}))
        record = records_from_rows([source])[0]
        self.assertEqual('alien_back', record['document'])
        self.assertEqual(['permission_date'], record['mismatches'])
        self.assertEqual(['serial_no', 'permission_date', 'expiry_date'], record['fieldKeys'])
        self.assertFalse(record['ssaSelected'])

    def test_stage_failures_override_success_but_upload_failure_does_not(self):
        invalid = records_from_rows([row(error_details='[{"stage":"SHADOW_PROVIDER","type":"InvalidProviderResponse"}]')])[0]
        self.assertEqual('failure', invalid['shadowState'])
        self.assertTrue(all(not c['comparable'] for c in invalid['fields'].values()))
        upload = records_from_rows([row(error_details='[{"stage":"IMAGE_UPLOAD","type":"IOException"}]')])[0]
        self.assertEqual('success', upload['shadowState'])
        self.assertTrue(upload['fields']['user_name']['comparable'])

    def test_elapsed_missing_invalid_negative_are_excluded_but_zero_remains_valid(self):
        for value, expected in ((None, None), ('', None), ('bad', None), (-1, None), (0, 0), ('17', 17)):
            record = records_from_rows([row(ekyc_provider_elapsed_ms=value)])[0]
            self.assertEqual(expected, record['ekycMs'])

    def test_sync_preserves_verified_path_when_same_request_source_is_blank(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / 'shadow.db')
            original = row()
            store.upsert_results([original])
            for missing in (None, '', ' \t'):
                with self.subTest(request_path=missing):
                    store.upsert_results([{**original, 'request_path': missing}])
                    saved = store.list_results()[0]
                    self.assertEqual('/api/ocr/passport-overseas', saved['request_path'])
                    self.assertEqual('passport_overseas', records_from_rows([saved])[0]['document'])
            store.upsert_results([{**original, 'request_path': '/api/ocr/idcard-driver'}])
            self.assertEqual('/api/ocr/idcard-driver', store.list_results()[0]['request_path'])

    def test_sync_does_not_transfer_stored_path_to_a_different_request(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(Path(directory) / 'shadow.db')
            original = row()
            for changed in ({'transaction_id': 'other-tx'}, {'attempt_id': 'other-attempt'}):
                with self.subTest(changed=changed):
                    store.upsert_results([original])
                    store.upsert_results([{**original, **changed, 'request_path': None}])
                    self.assertIsNone(store.list_results()[0]['request_path'])

    def test_old_sqlite_configs_migrate_without_inventing_document_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'shadow.db'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE shadow_configs(customer_id TEXT PRIMARY KEY,customer_name TEXT,enabled INTEGER,updated_at TEXT,synced_at TEXT)')
                db.execute("INSERT INTO shadow_configs VALUES('1','SAMPLE',1,'before','before')")
            store = LocalStore(path)
            saved = store.list_configs()[0]
            self.assertEqual(1, saved['enabled'])
            self.assertEqual('before', saved['updated_at'])
            self.assertTrue(all(saved[key] is None for key in DOCUMENTS))
            store.replace_configs(sample_configs())
            configurations = {c['customer_id']: c for c in store.status()['configs']}
            self.assertEqual(0, configurations['100']['idcard'])
            self.assertEqual(0, configurations['101']['enabled'])
            self.assertEqual(2, configurations['101']['passport_overseas'])
            self.assertIsNone(configurations['102']['alien_back'])
            LocalStore(path)  # repeated startup is idempotent
            self.assertEqual(configurations, {c['customer_id']: c for c in store.list_configs()})

    @patch.dict(os.environ, {'SHADOW_BACKFILL_LEGACY_UNTIL': ''})
    def test_backfills_never_call_other_documents_or_unselected_operations_even_forced(self):
        provider = ProviderSettings('mock', 'https://example.test/ocr', 'image', {}, {'ssa_mode': True}, 30, 0, '', None)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'shadow.db'
            store = LocalStore(path)
            sources = [row(doc_code=str(doc), op=op, id=f'{doc}-{op}') for doc in range(1, 6) for op in (0, 1, 2)]
            store.upsert_results(sources)
            store.replace_image_paths({r['id']: '/synthetic.enc' for r in sources})
            # Only confirmed overseas SSA/BOTH requests qualify; force cannot widen scope.
            self.assertEqual(['4-1', '4-2'], [r['id'] for r in load_candidates(path, (), '', '', None, True, True)])
            with patch('urllib.request.urlopen') as http:
                for source in sources:
                    if source['id'] in ('4-1', '4-2'):
                        continue
                    statuses = process_providers(source, b'image', {'shadow': provider}, path, io.StringIO(), 'r', True, True)
                    self.assertEqual({'shadow': 'skipped_scope'}, statuses)
                http.assert_not_called()

    def test_legacy_repair_requires_explicit_exclusive_cutoff(self):
        source = row(op='OCR', created_at='2026-09-23 00:00:00')
        self.assertFalse(overseas_backfill_allowed(source, 'ssa'))
        self.assertTrue(overseas_backfill_allowed(source, 'ssa', '2026-09-24'))
        self.assertFalse(overseas_backfill_allowed(source, 'ssa', '2026-09-23'))
        self.assertFalse(overseas_backfill_allowed(row('1', 0, created_at='2026-09-22'), 'ssa', '2026-09-24'))
        self.assertFalse(overseas_backfill_allowed(row(op=None), 'ssa', '2026-10-07'))

    def test_name_backfill_excludes_ssa_only_and_back_side(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'shadow.db'
            store = LocalStore(path)
            sources = []
            for index, op in enumerate((0, 1, 2)):
                source = row(op=op, id=str(index), shadow_result='{"success":true,"data":{}}')
                sources.append(source)
            store.upsert_results(sources)
            store.replace_image_paths({r['id']: '/synthetic.enc' for r in sources})
            self.assertEqual(['0', '2'], [r['id'] for r in name_candidates(path)])

    def test_numeric_ssa_operations_skip_previous_failure(self):
        for op in (1, 2, '1', '2', 'SSA', 'OCR_SSA'):
            source = row(op=op, shadow_result='{"result":{"code":"E0001"}}')
            self.assertEqual('skipped_failed', provider_skip_reason(source, 'shadow', {}))

    def test_repair_provenance_survives_source_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'shadow.db'
            store = LocalStore(path)
            source = row(op=0)
            store.upsert_results([source])
            update_local_results(path, '1', (False, 0), (True, .99))
            store.upsert_results([source])
            record = records_from_rows(store.list_results())[0]
            self.assertNotIn('ssaSources', record)
            self.assertEqual('OCR', record['operation'])
            self.assertFalse(record['ssaSelected'])
            self.assertIs(False, record['ssaEkyc'])
            with store.connect() as db:
                db.execute('DROP TABLE ssa_backfills')
                db.execute('DROP TABLE ssa_backfill_attempts')
                db.execute('DROP TABLE shadow_name_backfills')
            self.assertEqual(record, records_from_rows(store.list_results())[0])

    @unittest.skipUnless(shutil.which('node'), 'Node is required')
    def test_new_filters_update_stats_and_details_without_leaking_unselected_values(self):
        script = re.findall(r'<script>(.*?)</script>', render(records_from_rows(sample_rows())), re.S)[-1]
        harness = """
const assert=require('node:assert/strict'),elements=new Map();
const defaults={caseSort:'desc',casePageSize:'50',outcomeFilter:'all',ocrFieldFilter:'none',ssaFilter:'none'};
const document={documentElement:{dataset:{theme:'light'}},querySelectorAll:()=>[],getElementById(id){if(!elements.has(id))elements.set(id,{value:defaults[id]||'',style:{},dataset:{},handlers:{},addEventListener(e,f){this.handlers[e]=f},setCustomValidity(){},reportValidity(){},showModal(){},close(){}});return elements.get(id)}};
const localStorage={setItem(){}},setInterval=()=>0,fetch=async()=>{throw new Error('no network')};
"""
        assertions = r"""
const change=(id,value)=>{$(id).value=value;$(id).handlers.change({target:$(id)})};
const ids=()=>[...$('cases').innerHTML.matchAll(/data-detail="([^"]+)"/g)].map(m=>m[1]);
assert.ok(FIELD_META.some(f=>f.key==='passport_no'));
assert.ok(FIELD_META.some(f=>f.key==='jumin_no1'));assert.ok(FIELD_META.some(f=>f.key==='permission_date'));
assert.ok(!$('documentFilter').innerHTML.includes('value="idcard_driver"'));
assert.equal(DATA.find(r=>r.id==='69').documentLabel,'');
change('documentFilter','');assert.ok(ids().includes('69'));
assert.match($('cases').innerHTML,/<tr><td>10-06 11:01<\/td><td>[^<]*<\/td><td><\/td>/);
openDetail('69');assert.ok($('detailBody').innerHTML.includes('<small>신분증 종류</small><code></code>'));
assert.ok(!$('detailBody').innerHTML.includes('주민등록증/운전면허증 (과거)'));
change('documentFilter','driver_license');assert.equal(ids().length,13);assert.ok(ids().includes('13'));
assert.ok($('cases').innerHTML.includes('운전면허증'));
assert.ok($('ocrFieldFilter').innerHTML.includes('주민번호 앞자리 (jumin_no1)'));
assert.ok($('ocrFieldFilter').innerHTML.includes('면허번호 (driver_no)'));
assert.ok(!$('ocrFieldFilter').innerHTML.includes('passport_no'));
assert.ok(!$('documentFilter').innerHTML.includes('value="unknown"'));
assert.ok($('documentFilter').innerHTML.includes('value="driver_license"'));
openDetail('69');assert.ok($('detailBody').innerHTML.includes('요청 경로'));assert.ok($('detailBody').innerHTML.includes('/api/ocr/idcard-driver'));assert.ok(!$('detailBody').innerHTML.includes('provider-name'));assert.ok(!$('detailBody').innerHTML.includes('공급자 미수집'));assert.ok(!$('detailBody').innerHTML.includes('공급자 호출'));
change('ocrFieldFilter','driver_no');change('documentFilter','passport_overseas');assert.equal($('ocrFieldFilter').value,'none');
assert.ok($('ocrFieldFilter').innerHTML.includes('만료일 (expiry_date)'));assert.ok(!$('ocrFieldFilter').innerHTML.includes('driver_no'));
change('documentFilter','alien_back');assert.equal(ids().length,4);assert.ok($('ocrFieldFilter').innerHTML.includes('permission_date'));assert.ok(!$('ocrFieldFilter').innerHTML.includes('passport_no'));
openDetail('63');assert.ok($('detailBody').innerHTML.includes('array-value'));assert.ok($('detailBody').innerHTML.includes('체류 허가일'));
change('documentFilter','');assert.equal(casePageCount,2);
const configCells=()=>[...$('configRows').innerHTML.matchAll(/<td[^>]*>(.*?)<\/td>/g)].map(m=>m[1]);
showConfigs({configs:[{customer_id:'1',enabled:0,idcard:0,driver_license:2,passport:1,passport_overseas:2,alien:0,alien_back:null}]});
assert.equal(configCells().length,8);assert.ok(configCells()[1].includes('OCR</span>'));assert.ok(!configCells()[1].includes('OCR + SSA'));
assert.ok(configCells()[2].includes('OCR + SSA'));assert.ok(configCells()[3].includes('SSA</span>'));assert.ok(configCells()[4].includes('OCR + SSA'));assert.ok(configCells()[6].includes('OFF'));
assert.ok($('configRows').innerHTML.includes('config-paused'));assert.ok(!$('configRows').innerHTML.includes('status good'));
assert.ok(!$('configRows').innerHTML.includes('미사용'));assert.ok(!$('configRows').innerHTML.includes('전체 OFF'));assert.ok(!$('configRows').innerHTML.includes('선택 보존'));
showConfigs({configs:[{customer_id:'1',enabled:1,idcard:null,driver_license:2}]});assert.ok(configCells()[1].includes('OFF'));assert.ok(configCells()[2].includes('status good'));
showConfigs({configs:[{customer_id:'1',enabled:1,idcard:2,driver_license:0}]});assert.ok(configCells()[1].includes('status good'));assert.ok(configCells()[1].includes('OCR + SSA'));
showConfigs({configs:[]});assert.ok($('configRows').innerHTML.includes('colspan="8"'));
change('documentFilter','idcard');assert.equal(ids().length,12);assert.ok(!$('ocrFieldFilter').innerHTML.includes('driver_no'));
openDetail('13');assert.ok($('detailBody').innerHTML.includes('provider-useb'));assert.ok($('detailBody').innerHTML.includes('provider-ocr-trust'));assert.ok($('detailBody').innerHTML.includes('OCR Trust'));
assert.ok($('detailBody').innerHTML.includes('<small>신분증 종류</small><code>운전면허증</code>'));
assert.ok(!$('detailBody').innerHTML.includes('<small>분류 기준</small>'));
assert.ok(!$('detailBody').innerHTML.includes('공급자 호출'));assert.ok(!$('detailBody').innerHTML.includes('원래 요청 옵션'));assert.ok(!$('detailBody').innerHTML.includes('provider-call-grid'));
openDetail('70');assert.ok($('detailBody').innerHTML.includes('비교용 SSA 요청 실패'));assert.ok($('detailBody').innerHTML.includes('provider-useb'));assert.ok($('detailBody').innerHTML.includes('provider-ocr-trust'));
assert.ok(providerName('<script>bad</script>').includes('&lt;script&gt;'));assert.ok(providerName('<script>bad</script>').includes('provider-unknown'));
assert.ok(providerName('OCR_TRUST','ocr-trust-prod-fkr1').includes('OCR Trust(ocr-trust-prod-fkr1)'));
assert.ok(providerName('OCR_TRUST','<img onerror=x>').includes('&lt;img onerror=x&gt;'));
change('documentFilter','');
change('customer','no-such-customer');assert.equal(ids().length,0);change('customer','');
const backfill=DATA.find(r=>r.id==='65');openDetail('65');assert.ok(!$('detailBody').innerHTML.includes('과거 백필'));assert.ok(!$('detailBody').innerHTML.includes('수집 통계에서 제외'));assert.ok(ssaCell(backfill).includes('FAKE'));
const missing=DATA.find(r=>r.id==='67'); assert.ok(ssaCell(missing).includes('판정 불가'));
assert.ok(ssaProviderChip({...missing,operation:'OCR',ssaEkyc:false},'quram').includes('FAKE'));
const recovered={...DATA[0],id:'image-backfill:sample',transaction:'recovered-sample',resultSource:'image_backfill',ekycState:'success',shadowState:'success',ekycMs:17,shadowMs:29};
DATA.push(recovered);$('caseIdSearch').value='recovered-sample';render();
const expected=filtered();
assert.equal($('bothSuccess').textContent,pct(expected.filter(r=>r.ekycState==='success'&&r.shadowState==='success').length,expected.length));
assert.equal([...$('matrix').innerHTML.matchAll(/<b>([^<]+)<\/b>/g)].reduce((n,m)=>n+Number(m[1]),0),expected.filter(r=>['success','failure'].includes(r.ekycState)&&['success','failure'].includes(r.shadowState)).length);
assert.ok($('latencyDelta').textContent.includes(`측정 ${expected.filter(r=>typeof r.shadowMs==='number').length}건`));
assert.ok($('cases').innerHTML.includes('data-detail="image-backfill:sample"'));
openDetail('image-backfill:sample');assert.ok(!$('detailBody').innerHTML.includes('원본 지표에서 제외'));

"""
        result = subprocess.run([shutil.which('node'), '-'], input=harness+script+assertions, text=True, capture_output=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)


if __name__ == '__main__':
    unittest.main()
