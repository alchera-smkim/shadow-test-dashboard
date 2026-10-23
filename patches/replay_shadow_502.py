#!/usr/bin/env python3
"""Replay only the 21 selected historical Shadow images; do not update any DB.

Images use the exact original S3 object, or its verified dashboard backup when
the S3 object is no longer available. Decryption stays in memory. HTTP status,
response headers and unmodified body bytes are retained.
The historical production endpoint is pinned; no STG or backfill settings apply.
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from shadow_app.backfill_ssa import encode_multipart
from shadow_app.dashboard.generator import shadow_image_matches_result
from shadow_app.images.decrypt import decrypt_image, detect_ext

ENDPOINT = 'https://ocr-trust-prod.useb.co.kr/ocr/passport-overseas'
DASHBOARD = 'http://10.3.57.31:8765'
OUTPUT = ROOT / 'logs/shadow_502_replay_2026-10-19'
SELECTED_HEADERS = {'content-type', 'server', 'cf-ray', 'x-correlation-id',
                    'x-request-id', 'traceparent', 'content-length'}


def now():
    return datetime.now(timezone.utc).isoformat()


def private_write(path: Path, data: bytes):
    staged = path.with_name(path.name + '.tmp')
    with staged.open('wb') as stream:
        os.chmod(staged, 0o600)
        stream.write(data)
    staged.replace(path)


def write_json(path: Path, payload):
    private_write(path, (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode())


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http(opener, request, timeout=30):
    started = time.monotonic()
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        raw = response.read()
        headers = list(response.headers.raw_items())
        return {'http_status': response.code, 'reason': response.reason,
                'url': response.geturl(), 'headers': headers,
                'elapsed_ms': round((time.monotonic() - started) * 1000, 2)}, raw


def body_summary(raw: bytes):
    out = {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        out['format'] = 'non_json'
        text = raw.decode('utf-8', errors='replace')
        if text.strip().startswith('error code:') and len(text) < 100:
            out['plain_error_body'] = text
        return out
    out['format'] = 'json'
    if not isinstance(payload, dict):
        out['json_type'] = type(payload).__name__
        return out
    out['top_keys'] = list(payload)
    result = payload.get('result')
    content = payload.get('content')
    if isinstance(result, dict):
        out['result_code'] = result.get('code')
        out['result_message'] = result.get('message')
    if isinstance(content, dict):
        out['content_code'] = content.get('code')
        out['auto_confirm_present'] = 'auto_confirm' in content
        if 'auto_confirm' in content:
            out['auto_confirm'] = content['auto_confirm']
        out['content_keys'] = list(content)
    for key in ('status', 'title', 'detail'):
        if key in payload:
            out[key] = payload[key]
    return out


def load_manifest():
    original = json.loads((ROOT / 'logs/shadow_502_log_lookup_2026-10-07_14.json').read_text())
    snapshot = Path('/private/tmp/shadow_audit_20261015_dashboard.html').read_text()
    pos = snapshot.index('const DATA=') + len('const DATA=')
    rows, _ = json.JSONDecoder().raw_decode(snapshot[pos:])
    by_id = {str(row['id']): row for row in rows}
    selected = []
    assert len(original['records']) == 21
    for record in original['records']:
        row_id = str(record['production_result_id'])
        row = by_id[row_id]
        assert row['attempt'] == record['attempt_id']
        assert row['transaction'] == record['transaction_id']
        assert row['operation'] == 'OCR_SSA'
        assert shadow_image_matches_result(row['s3Path'], row['transaction'], row['attempt'])
        selected.append({'production_result_id': row_id, 'attempt_id': row['attempt'],
                         'transaction_id': row['transaction'], 's3_key': row['s3Path'],
                         'original_created_at_kst': record['db_created_at_kst'],
                         'original_http_status': record['shadow_http_status'],
                         'original_raw_body': record['shadow_raw_body']})
    assert len({row['production_result_id'] for row in selected}) == 21
    return selected


def dashboard_catalog(opener, selected):
    meta, raw = http(opener, urllib.request.Request(DASHBOARD + '/'), 30)
    if meta['http_status'] != 200:
        raise ValueError('Dashboard catalog is not available')
    page = raw.decode('utf-8')
    pos = page.index('const DATA=') + len('const DATA=')
    rows, _ = json.JSONDecoder().raw_decode(page[pos:])
    by_id = {str(row['id']): row for row in rows}
    verified = {}
    for original in selected:
        row_id = original['production_result_id']
        row = by_id.get(row_id)
        if row is None:
            continue
        if (row.get('transaction') == original['transaction_id']
                and row.get('attempt') == original['attempt_id']
                and row.get('s3Path') == original['s3_key']
                and row.get('imageAvailable') is True
                and original['s3_key'].rsplit('/', 1)[-1] in row.get('backupPath', '')):
            verified[row_id] = {'source': 'verified_original_shadow_object_backup',
                                'backup_path': row['backupPath']}
    print(json.dumps({'dashboard_exact_original_backups_verified': len(verified)}), flush=True)
    return verified


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--limit', type=int)
    args = parser.parse_args()
    selected = load_manifest()
    if not args.apply:
        print(json.dumps({'target': ENDPOINT, 'selected': len(selected),
                          'ssa_mode': 'true (text/plain)', 'ocr_retries': 0,
                          'image_source': 'exact original encrypted S3 objects',
                          'apply': False}, ensure_ascii=False))
        return
    OUTPUT.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(OUTPUT, 0o700)
    bodies = OUTPUT / 'responses'
    bodies.mkdir(mode=0o700, exist_ok=True)
    config = dotenv_values(ROOT / '.env', interpolate=False)
    for key in ('STORAGE_GCM_V1_KEY',):
        if config.get(key):
            os.environ[key] = config[key]
    s3 = boto3.client('s3', region_name=config.get('AWS_REGION'),
                      aws_access_key_id=config.get('AWS_ACCESS_KEY'),
                      aws_secret_access_key=config.get('AWS_SECRET_KEY'),
                      config=Config(connect_timeout=10, read_timeout=30,
                                    retries={'total_max_attempts': 1}))
    opener = urllib.request.build_opener(NoRedirects())
    report_path = OUTPUT / 'report.json'
    if report_path.exists():
        report = json.loads(report_path.read_text())
    else:
        report = {'started_at_utc': now(), 'endpoint': ENDPOINT, 'requested_total': 21,
                  'source_report': 'logs/shadow_502_log_lookup_2026-10-07_14.json',
                  'request': {'method': 'POST', 'file_field': 'image', 'filename': 'shadow-image',
                              'image_content_type': 'application/octet-stream',
                              'ssa_mode': 'true', 'ssa_mode_content_type': 'text/plain; charset=UTF-8',
                              'timeout_seconds': 30, 'automatic_retries': 0,
                              'automatic_redirects': False},
                  'limitations': ['This replays against the current production deployment, not a restored historical SDK build.',
                                  'Original multipart filename/headers were not stored; replay uses filename shadow-image.',
                                  'Images and original DB results are not modified; decrypted image bytes are never written to disk.'],
                  'records': []}
        request = urllib.request.Request(ENDPOINT.split('/ocr/', 1)[0] + '/actuator/info',
                                         headers={'Accept': 'application/json'})
        try:
            meta, raw = http(opener, request, 10)
            private_write(OUTPUT / 'deployment-info.body', raw)
            write_json(OUTPUT / 'deployment-info.headers.json', meta)
            report['deployment_info'] = {**meta, 'summary': body_summary(raw)}
        except Exception as error:
            report['deployment_info'] = {'error_type': type(error).__name__}
        write_json(report_path, report)
    report['image_source_policy'] = 'Exact original S3 key; if unavailable, dashboard backup with matching row/TID/attempt/S3 key/object basename.'
    existing = {record['production_result_id']: record for record in report['records']}
    pending = [record for record in selected if record['production_result_id'] not in existing
               or (existing[record['production_result_id']]['phase'] == 'failed'
                   and 'request_at_utc' not in existing[record['production_result_id']])]
    if args.limit is not None:
        pending = pending[:args.limit]
    print(json.dumps({'endpoint': ENDPOINT, 'already_recorded': len(existing), 'will_request': len(pending)}), flush=True)
    backups = None
    for manifest in pending:
        row_id = manifest['production_result_id']
        record = {**manifest, 'started_at_utc': now(), 'phase': 'fetch_image'}
        previous = existing.get(row_id)
        if previous is not None:
            record['previous_fetch_failures'] = previous.get('previous_fetch_failures', []) + [
                {'at': previous['started_at_utc'], 'type': previous.get('error_type')}]
            report['records'].remove(previous)
        try:
            try:
                response = s3.get_object(Bucket=config['AWS_BUCKET_NAME'], Key=manifest['s3_key'])
                encrypted = response['Body'].read()
                response['Body'].close()
                image = decrypt_image(encrypted, config.get('DB_HEX_SECRET_KEY', ''))
                source = {'source': 'exact_original_s3_object', 'encrypted_bytes': len(encrypted)}
            except ClientError as error:
                if error.response.get('Error', {}).get('Code') != 'NoSuchKey':
                    raise
                if backups is None:
                    backups = dashboard_catalog(opener, selected)
                if row_id not in backups:
                    raise ValueError('Exact original image backup could not be verified') from error
                image_meta, image = http(opener, urllib.request.Request(
                    f'{DASHBOARD}/api/images/{row_id}'), 30)
                if image_meta['http_status'] != 200:
                    raise ValueError('Verified image backup could not be read')
                source = {**backups[row_id], 'original_s3_get_error': 'NoSuchKey'}
            record['image'] = {**source, 'decrypted_bytes': len(image),
                               'detected_extension': detect_ext(image),
                               'sha256': hashlib.sha256(image).hexdigest()}
            assert image and len(image) <= 20 * 1024 * 1024
            body, boundary = encode_multipart('image', 'shadow-image', image,
                                             'application/octet-stream', {'ssa_mode': 'true'})
            correlation_id = str(uuid.uuid4())
            headers = {'Content-Type': f'multipart/form-data; boundary={boundary}',
                       'Accept': 'application/json', 'Accept-Encoding': 'identity',
                       'User-Agent': 'shadow-502-replay/2026-10-19',
                       'X-Correlation-Id': correlation_id}
            record.update(phase='calling_ocr', request_at_utc=now(), request_correlation_id=correlation_id)
            report['records'].append(record)
            write_json(report_path, report)
            request = urllib.request.Request(ENDPOINT, data=body, headers=headers, method='POST')
            meta, raw = http(opener, request)
            private_write(bodies / f'{row_id}.body', raw)
            write_json(bodies / f'{row_id}.headers.json', meta)
            record.update(phase='complete', completed_at_utc=now(),
                          response={**meta, 'body_file': f'responses/{row_id}.body',
                                    'headers_file': f'responses/{row_id}.headers.json',
                                    'summary': body_summary(raw)})
            relevant = {name: value for name, value in meta['headers'] if name.lower() in SELECTED_HEADERS}
            print(json.dumps({'id': row_id, 'status': meta['http_status'], 'headers': relevant,
                              'summary': body_summary(raw)}, ensure_ascii=False), flush=True)
        except Exception as error:
            record.update(phase='failed', completed_at_utc=now(), error_type=type(error).__name__)
            if record not in report['records']:
                report['records'].append(record)
            print(json.dumps({'id': row_id, 'phase': 'failed', 'error_type': type(error).__name__}), flush=True)
        finally:
            report['updated_at_utc'] = now()
            report['counts'] = dict(Counter(str(r.get('response', {}).get('http_status', r['phase']))
                                            for r in report['records']))
            write_json(report_path, report)
    print(json.dumps({'recorded': len(report['records']), 'counts': report['counts'],
                      'report': str(report_path)}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
