"""Deterministic synthetic requests; never read or write operational data."""
from __future__ import annotations

import copy
import json

from shadow_app.contracts import DOCUMENTS
from .generator import COLUMNS, FIELD_PROFILES


def sample_rows():
    rows = []
    values = {
        'user_name': 'SAMPLE USER', 'jumin_no1': '900101', 'jumin_no2': '0000000',
        'issue_date': '20240101', 'driver_no': 'SAMPLE-LICENSE-01',
        'expiry_date1': '20260101', 'expiry_date2': '20261231',
        'serial_no': 'SAMPLE-SERIAL', 'driver_type': 'SAMPLE CLASS',
        'country': 'SAMPLE COUNTRY', 'country_code': 'ZZZ', 'visa': 'SAMPLE VISA',
        'issue_no1': '900101', 'issue_no2': '0000000', 'passport_no': 'SAMPLE000',
        'mrz1': 'SYNTHETIC MRZ LINE ONE', 'mrz2': 'SYNTHETIC MRZ LINE TWO',
        'gender': 'M', 'birth_date': '19900101', 'expiry_date': '20300101',
        'nationality': 'ZZZ', 'permission_date': ['20240101', '20250101'],
    }
    for doc_index, (doc, label) in enumerate(DOCUMENTS.items(), 1):
        for op in ((0,) if doc == 'alien_back' else (0, 1, 2)):
            for scenario in range(4):
                index = len(rows) + 1
                data = {key: copy.deepcopy(values.get(key)) for key in FIELD_PROFILES[doc]}
                if doc == 'alien_back':
                    data['expiry_date'] = ['20250101', '20260101']
                else:
                    data['id_type'] = str(doc_index)
                shadow_data = copy.deepcopy(data)
                if op != 0:
                    data.update(id_real=True, id_confidence='0.99')
                    shadow_data.update(id_real=scenario != 1, id_confidence='0.98')
                if scenario == 1:
                    key = 'serial_no' if doc == 'alien_back' else 'user_name'
                    shadow_data[key] = 'SAMPLE USXR' if key == 'user_name' else 'SAMPLE-OTHER'
                if scenario == 2 and doc == 'alien_back':
                    shadow_data['permission_date'][1] = '20250201'
                if scenario == 2 and doc == 'passport_overseas':
                    shadow_data['id_type'] = '3'
                    data['expiry_date'] = '300101'
                ekyc = {'success': True, 'message': 'Synthetic response', 'data': data}
                shadow = {'result': {'code': 'G0001', 'message': 'Synthetic response'},
                          'content': {**shadow_data, 'auto_confirm': scenario != 2}}
                errors = []
                if scenario == 3:
                    shadow = {'type': 'about:blank', 'status': 503, 'code': 'Z0002',
                              'detail': 'Synthetic provider unavailable'}
                    errors = [{'stage': 'SHADOW_PROVIDER', 'type': 'HttpServerError'}]
                rows.append({**dict.fromkeys(COLUMNS, ''), 'id': str(index),
                    'transaction_id': f'demo-tx-{index:03d}', 'attempt_id': f'demo-attempt-{index:03d}',
                    'customer_id': str(100 + (index % 3)),
                    'request_path': '/api/ocr/idcard-driver' if doc in ('idcard', 'driver_license') else '/api/ocr/' + doc.replace('_', '-'),
                    'customer_name': ('예시 고객사 A', '예시 고객사 B', '예시 고객사 C')[index % 3],
                    'requested_operations': op, 's3_image_url': f'synthetic/{index}.svg',
                    'created_at': f'2026-10-06 10:{index % 60:02d}:00',
                    'ekyc_result': json.dumps(ekyc), 'shadow_result': json.dumps(shadow),
                    'error_details': json.dumps(errors), 'ekyc_provider_elapsed_ms': 110 + index * 7,
                    'shadow_provider_elapsed_ms': 95 + index * 6})
    # Legacy repair, no discriminator, selected SSA with no verdict, and missing timing.
    extra = copy.deepcopy(rows[36])
    extra.update(id='65', transaction_id='demo-legacy', attempt_id='demo-legacy-attempt',
                 requested_operations='OCR', created_at='2026-09-23 12:00:00',
                 ssa_backfill_sources={'quram': True, 'shadow': True})
    for provider in ('ekyc_result', 'shadow_result'):
        response = json.loads(extra[provider])
        response.get('data', response.get('content')).update(id_real=False, id_confidence=0)
        extra[provider] = json.dumps(response)
    rows.append(extra)
    for index, op in ((66, None), (67, 1), (68, 2)):
        rows.append({**dict.fromkeys(COLUMNS, ''), 'id': str(index),
            'transaction_id': f'demo-unknown-{index}', 'attempt_id': f'demo-unknown-attempt-{index}',
            'customer_id': '100', 'customer_name': '예시 고객사 A', 'requested_operations': op,
            'created_at': '2026-10-06 11:00:00', 's3_image_url': f'synthetic/{index}.svg',
            'ekyc_result': '{"success":true,"data":{}}',
            'shadow_result': '{"result":{"code":"G0001"},"content":{"auto_confirm":true}}'})
    # Request route still identifies the shared group when eKYC recognizes no ID.
    failed = copy.deepcopy(rows[12])
    failed.update(id='69', transaction_id='demo-unrecognized-idcard-driver',
                  attempt_id='demo-unrecognized-attempt', document_type=None,
                  request_path='/api/ocr/idcard-driver', requested_operations=0,
                  s3_image_url='synthetic/69.svg', created_at='2026-10-06 11:01:00',
                  ekyc_result=json.dumps({'success': False, 'message': 'Synthetic OCR not recognized', 'data': {}}))
    rows.append(failed)
    return rows


def sample_configs():
    return [
        {'customer_id': '100', 'customer_name': '예시 고객사 A', 'enabled': 1,
         'idcard': 0, 'driver_license': 2, 'passport': 1, 'passport_overseas': 2,
         'alien': 1, 'alien_back': 0, 'updated_at': '2026-10-06 09:00:00'},
        {'customer_id': '101', 'customer_name': '예시 고객사 B', 'enabled': 0,
         'idcard': 0, 'driver_license': None, 'passport': 2, 'passport_overseas': 2,
         'alien': 0, 'alien_back': None, 'updated_at': '2026-10-06 09:30:00'},
        {'customer_id': '102', 'customer_name': '예시 고객사 C', 'enabled': 0,
         **dict.fromkeys(DOCUMENTS), 'updated_at': None},
    ]
