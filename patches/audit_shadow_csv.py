#!/usr/bin/env python3
"""Audit a headerless DB CSV without retaining OCR personal fields in output."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re


def parse(value):
    if value == '':
        return None, 'empty'
    try:
        def invalid_constant(text):
            raise ValueError(text)
        result = json.loads(value, parse_constant=invalid_constant)
    except (ValueError, TypeError):
        return None, 'invalid_json'
    return result, ('null' if result is None else type(result).__name__)


def codes(payload):
    if not isinstance(payload, dict):
        return []
    found = []
    for key in ['code', 'error_code']:
        if isinstance(payload.get(key), str):
            found.append((key, payload[key]))
    for key in ['result', 'content']:
        part = payload.get(key)
        if isinstance(part, dict) and isinstance(part.get('code'), str):
            found.append((key + '.code', part['code']))
    return found


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('source', type=Path)
    ap.add_argument('--output', required=True, type=Path)
    args = ap.parse_args()
    source_bytes = args.source.read_bytes()
    with args.source.open(encoding='utf-8-sig', newline='') as f:
        rows = list(csv.reader(f))
    assert rows and all(len(row) == 13 for row in rows)
    assert all(row[0].isdigit() for row in rows), 'Expected headerless DB export'

    # Positional meanings are confirmed from every response's JSON shape.
    # This export's Shadow response is D, not the H position in local-store SQL.
    assert all(isinstance(parse(r[3])[0], dict) for r in rows)
    assert all(isinstance(parse(r[7])[0], dict) for r in rows)
    assert any('result' in parse(r[3])[0] for r in rows)
    assert all('success' in parse(r[7])[0] for r in rows)

    kinds = Counter()
    app_codes = Counter()
    code_paths = Counter()
    explicit_statuses = Counter()
    auto_confirm = Counter()
    error_types = Counter()
    raw_formats = Counter()
    token_occurrences = Counter()
    daily = defaultdict(Counter)
    anomalies = []
    auto_false = []
    records_502 = []
    structural_issues = []
    shape_counts = Counter()
    e_kyc_codes = Counter()

    for csv_row, row in enumerate(rows, 1):
        ident = {'csv_row': csv_row, 'result_id': row[0], 'transaction_id': row[1],
                 'attempt_id': row[4], 'created_at': row[9]}
        payload, kind = parse(row[3])
        e_kyc, _ = parse(row[7])
        errors, error_kind = parse(row[8])
        kinds[kind] += 1
        day = row[9][:10]
        daily[day]['total'] += 1
        token_occurrences.update(re.findall(r'\bY\d{4}\b', row[3]))
        for path, code in codes(payload):
            app_codes[code] += 1
            code_paths[path + ':' + code] += 1
        if e_kyc.get('error_code') is not None:
            e_kyc_codes[str(e_kyc['error_code'])] += 1

        error_pairs = []
        if isinstance(errors, list):
            error_pairs = sorted({(str(x.get('stage')), str(x.get('type')))
                                  for x in errors if isinstance(x, dict)})
            for stage, error_type in error_pairs:
                error_types[stage + ':' + error_type] += 1
        elif error_kind not in ['null', 'empty']:
            structural_issues.append({**ident, 'issue': 'error_details_not_array'})

        status = None
        raw_info = None
        if isinstance(payload, dict):
            shape_counts[','.join(sorted(payload))] += 1
            status = payload.get('shadow_http_status', payload.get('status'))
            if status is not None:
                explicit_statuses[str(status)] += 1
            if 'shadow_raw_body' in payload:
                raw = payload['shadow_raw_body']
                raw_payload, raw_kind = parse(raw)
                raw_formats[raw_kind] += 1
                raw_info = {'format': raw_kind,
                            'bytes_utf8': len(raw.encode()) if isinstance(raw, str) else None}
                # Only retain this known generic error text, never arbitrary OCR text.
                if isinstance(raw, str) and re.fullmatch(r'error code: \d+\s*', raw):
                    raw_info['generic_error_text'] = raw
                for path, code in codes(raw_payload):
                    app_codes[code] += 1
                    code_paths['shadow_raw_body.' + path + ':' + code] += 1

            content = payload.get('content')
            if isinstance(content, dict) and 'auto_confirm' in content:
                flag = content['auto_confirm']
                flag_name = ('true' if flag else 'false') if type(flag) is bool else ('null' if flag is None else 'other_type')
            else:
                flag_name = 'missing'
            auto_confirm[flag_name] += 1
            if flag_name == 'false':
                auto_false.append(ident)
            if payload.get('result', {}).get('code') == 'G0001':
                daily[day]['G0001'] += 1
                if flag_name not in ['true', 'false']:
                    structural_issues.append({**ident, 'issue': 'G0001_auto_confirm_not_boolean'})
        else:
            auto_confirm['unreadable_payload'] += 1
            structural_issues.append({**ident, 'issue': 'shadow_result_not_object', 'format': kind})

        is_problem = (kind != 'dict' or raw_info is not None
                      or any(code != 'G0001' for _, code in codes(payload))
                      or bool(error_pairs))
        if is_problem:
            item = {**ident, 'stored_shadow_format': kind, 'http_status': status,
                    'application_codes': codes(payload), 'raw_response': raw_info,
                    'error_details': [{'stage': s, 'type': t} for s, t in error_pairs],
                    'ekyc_error_code': e_kyc.get('error_code')}
            anomalies.append(item)
            if str(status) == '502':
                records_502.append(item)
                daily[day]['502'] += 1

    id_counts = Counter(r[0] for r in rows)
    attempt_counts = Counter(r[4] for r in rows)
    report = {
        'analyzed_at_utc': datetime.now(timezone.utc).isoformat(),
        'source': {'path': str(args.source.resolve()), 'bytes': len(source_bytes),
                   'sha256': hashlib.sha256(source_bytes).hexdigest(),
                   'has_header': False, 'rows': len(rows), 'columns': 13,
                   'shadow_response_column': 'D (4th column)',
                   'ekyc_response_column': 'H (8th column)',
                   'time_zone': 'Not encoded in CSV timestamps; no timezone conversion applied'},
        'date_range': {'from': min(r[9] for r in rows), 'to': max(r[9] for r in rows)},
        'stored_shadow_json_types': dict(kinds),
        'stored_shadow_shapes': dict(shape_counts),
        'application_codes': dict(app_codes),
        'application_code_paths': dict(code_paths),
        'explicit_http_statuses_in_shadow_payload': dict(explicit_statuses),
        'normal_result_G0001_count': app_codes['G0001'],
        'Y0001_count': app_codes['Y0001'], 'Y0006_count': app_codes['Y0006'],
        'Y_code_token_occurrences_in_shadow_cell': dict(token_occurrences),
        'non_json_raw_response_count': raw_formats['invalid_json'],
        'wrapped_raw_response_formats': dict(raw_formats),
        'auto_confirm': dict(auto_confirm),
        'error_details_stage_type_counts': dict(error_types),
        'daily_counts': {d: {'total': daily[d]['total'], 'G0001': daily[d]['G0001'],
                             '502': daily[d]['502']} for d in sorted(daily)},
        'unique_result_ids': len(id_counts), 'duplicate_result_ids': [x for x, n in id_counts.items() if n > 1],
        'unique_attempt_ids': len(attempt_counts), 'duplicate_attempt_ids': [x for x, n in attempt_counts.items() if n > 1],
        'unique_transaction_ids': len({r[1] for r in rows}),
        'records_502': sorted(records_502, key=lambda x: x['created_at']),
        'auto_confirm_false_records': auto_false,
        'structural_issues': structural_issues,
        'all_anomaly_records': anomalies,
        'interpretation_limits': [
            'G0001 is an application response code; HTTP 200 is not independently stored for those rows.',
            'No deployment timestamp/version is included, so this file cannot establish whether any error occurred before or after a specific deployment.',
            'Absence of Y0001/Y0006 in a non-JSON stored body does not establish absence of those codes in OCR server internal logs.',
            'No Y0006/422 error sample is present to verify the new error-response contract.',
            'The dataset starts October 16 and does not cover the original October 7-14 set.'
        ],
    }
    assert sum(report['daily_counts'][x]['total'] for x in daily) == len(rows)
    assert app_codes['G0001'] + len(records_502) == len(rows)
    assert kinds['dict'] == len(rows)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('w') as out:
        os.chmod(args.output, 0o600)
        json.dump(report, out, ensure_ascii=False, indent=2)
        out.write('\n')
    print(json.dumps({k: report[k] for k in ['source', 'date_range', 'application_codes',
        'explicit_http_statuses_in_shadow_payload', 'non_json_raw_response_count',
        'auto_confirm', 'daily_counts', 'error_details_stage_type_counts',
        'structural_issues', 'records_502']}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
