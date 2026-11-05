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
                options = {'ssa_mode': op != 0 and scenario == 1, 'secret_mode': False}
                if doc == 'driver_license':
                    options['driver_type'] = scenario == 2
                    options['serial_mode'] = False
                endpoint = '/ocr/idcard-driver' if doc in ('idcard', 'driver_license') else '/ocr/' + doc.replace('_', '-')
                shadow_endpoint = '/ocr/driver-license' if doc == 'driver_license' else '/ocr/' + doc.replace('_', '-')
                baseline = op != 0 and not options['ssa_mode']
                reference_ms = 110 + index * 7
                calls = [
                    {'phase': 'ORIGINAL', 'provider': 'USEB', 'endpoint': 'https://lb1.useb.co.kr' + endpoint,
                     'invoked': True, 'success': True, 'httpStatus': 200,
                     'elapsedMs': reference_ms - 30 if baseline else reference_ms},
                    {'phase': 'BASELINE_SSA', 'provider': 'USEB', 'endpoint': 'https://lb1.useb.co.kr' + endpoint,
                     'invoked': baseline, 'success': True if baseline else None,
                     'httpStatus': 200 if baseline else None, 'elapsedMs': reference_ms if baseline else None,
                     'skipReason': None if baseline else 'ORIGINAL_SSA_ENABLED' if options['ssa_mode'] else 'SSA_DISABLED'},
                    {'phase': 'SHADOW', 'provider': 'OCR_TRUST',
                     'endpoint': 'https://ocr-trust-prod.useb.co.kr' + shadow_endpoint,
                     'invoked': True, 'success': scenario != 3,
                     'httpStatus': 503 if scenario == 3 else 200, 'elapsedMs': 95 + index * 6,
                     'failureType': 'HttpServerError' if scenario == 3 else None},
                ]
                rows.append({**dict.fromkeys(COLUMNS, ''), 'id': str(index),
                    'transaction_id': f'demo-tx-{index:03d}', 'attempt_id': f'demo-attempt-{index:03d}',
                    'customer_id': str(100 + (index % 3)),
                    'request_path': '/api/ocr/idcard-driver' if doc in ('idcard', 'driver_license') else '/api/ocr/' + doc.replace('_', '-'),
                    'request_options': json.dumps(options), 'provider_calls': json.dumps(calls),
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
                 request_options=None, provider_calls=None,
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
    # Keep unclassified shared-route requests with a blank document label.
    failed = copy.deepcopy(rows[12])
    failed.update(id='69', transaction_id='demo-unrecognized-idcard-driver',
                  attempt_id='demo-unrecognized-attempt', document_type=None,
                  request_path='/api/ocr/idcard-driver', requested_operations=0,
                  request_options=None, provider_calls=None,
                  s3_image_url='synthetic/69.svg', created_at='2026-10-06 11:01:00',
                  ekyc_result=json.dumps({'success': False, 'message': 'Synthetic OCR not recognized', 'data': {}}))
    rows.append(failed)
    # The original OCR succeeds while an additional baseline SSA call fails.
    baseline_failure = copy.deepcopy(rows[20])
    baseline_failure.update(id='70', transaction_id='demo-baseline-failure',
                            attempt_id='demo-baseline-failure-attempt', created_at='2026-10-06 11:02:00',
                            s3_image_url='synthetic/70.svg',
                            ekyc_result=json.dumps({'success': False, 'error_code': 'O008', 'message': 'Synthetic baseline SSA failure'}),
                            error_details=json.dumps([{'stage': 'EKYC_PROVIDER', 'type': 'ProviderReportedFailure'}]))
    calls = json.loads(baseline_failure['provider_calls'])
    calls[1].update(success=False, httpStatus=502, failureType='ProviderReportedFailure')
    baseline_failure['provider_calls'] = json.dumps(calls)
    rows.append(baseline_failure)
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
