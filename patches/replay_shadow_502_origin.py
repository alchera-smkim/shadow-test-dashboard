#!/usr/bin/env python3
"""Replay the same 21 images through the production ALB, excluding Cloudflare.

Preserve the public URL's Host, TLS SNI and certificate verification. Only the
TCP destination is overridden. Images remain in memory; no database is changed.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import urllib.request
import uuid

from replay_shadow_502 import (
    DASHBOARD, ENDPOINT, OUTPUT as PUBLIC_OUTPUT, ROOT, NoRedirects,
    body_summary, dashboard_catalog, encode_multipart, http, now, write_json,
)

ORIGIN = 'alb-ais-ot-prod-145630082-fb6707ebb8d4.kr-fin.lb.naverncp.com'
PUBLIC_HOST = 'ocr-trust-prod.useb.co.kr'
OUTPUT = ROOT / 'logs/shadow_502_origin_replay_2026-10-19'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--limit', type=int)
    args = parser.parse_args()
    baseline = json.loads((PUBLIC_OUTPUT / 'report.json').read_text())
    selected = baseline['records']
    assert len(selected) == 21
    assert len({r['production_result_id'] for r in selected}) == 21
    if not args.apply:
        print(json.dumps({'endpoint': ENDPOINT, 'connect_to': ORIGIN,
                          'selected': 21, 'certificate_verification': True,
                          'automatic_retries': 0, 'apply': False}))
        return

    os.umask(0o077)
    OUTPUT.mkdir(parents=True, mode=0o700, exist_ok=True)
    responses = OUTPUT / 'responses'
    responses.mkdir(mode=0o700, exist_ok=True)
    addresses = sorted({r[4][0] for r in socket.getaddrinfo(
        ORIGIN, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)})
    assert addresses
    # Pin the address resolved for the actual ALB hostname, never a Cloudflare IP.
    origin_ip = addresses[0]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirects())
    backups = dashboard_catalog(opener, selected)
    assert len(backups) == 21

    report_path = OUTPUT / 'report.json'
    if report_path.exists():
        report = json.loads(report_path.read_text())
    else:
        report = {
            'started_at_utc': now(), 'endpoint': ENDPOINT,
            'connection': {'origin_hostname': ORIGIN, 'resolved_ipv4': addresses,
                           'pinned_destination_ip': origin_ip, 'destination_port': 443,
                           'http_host': PUBLIC_HOST, 'tls_sni': PUBLIC_HOST,
                           'certificate_verification': True, 'use_environment_proxy': False,
                           'automatic_redirects': False, 'automatic_retries': 0},
            'request': baseline['request'],
            'baseline_report': str(PUBLIC_OUTPUT / 'report.json'),
            'image_policy': 'Current verified original backup; SHA256 must equal the earlier public-endpoint replay.',
            'limitations': ['Connects directly to the production ALB, not directly to a Pod.',
                            'Uses the current production deployment, not the restored historical SDK build.'],
            'records': [],
        }
    attempted = {r['production_result_id'] for r in report['records'] if 'request_at_utc' in r}
    pending = [r for r in selected if r['production_result_id'] not in attempted]
    if args.limit is not None:
        pending = pending[:args.limit]
    print(json.dumps({'origin_ip': origin_ip, 'already_attempted': len(attempted),
                      'will_request': len(pending)}), flush=True)

    for original in pending:
        row_id = original['production_result_id']
        meta, image = http(opener, urllib.request.Request(f'{DASHBOARD}/api/images/{row_id}'), 30)
        assert meta['http_status'] == 200
        image_hash = hashlib.sha256(image).hexdigest()
        assert image_hash == original['image']['sha256']
        assert 0 < len(image) <= 20 * 1024 * 1024
        multipart, boundary = encode_multipart('image', 'shadow-image', image,
                                               'application/octet-stream', {'ssa_mode': 'true'})
        correlation = str(uuid.uuid4())
        raw_path = responses / f'{row_id}.body'
        header_path = responses / f'{row_id}.headers'
        command = [
            '/usr/bin/curl', '--noproxy', '*',
            '--connect-to', f'{PUBLIC_HOST}:443:{ORIGIN}:443',
            '--resolve', f'{ORIGIN}:443:{origin_ip}',
            '--connect-timeout', '10', '--max-time', '30', '--silent', '--show-error',
            '--request', 'POST', '--data-binary', '@-',
            '--header', f'Content-Type: multipart/form-data; boundary={boundary}',
            '--header', 'Accept: application/json', '--header', 'Accept-Encoding: identity',
            '--header', 'Expect:', '--user-agent', 'shadow-502-replay/2026-10-19',
            '--header', f'X-Correlation-Id: {correlation}',
            '--dump-header', str(header_path), '--output', str(raw_path),
            '--write-out', '%{json}', ENDPOINT,
        ]
        record = {
            'production_result_id': row_id, 'attempt_id': original['attempt_id'],
            'transaction_id': original['transaction_id'],
            'image_sha256': image_hash, 'image_matches_public_replay': True,
            'request_at_utc': now(), 'request_correlation_id': correlation,
            'phase': 'calling_origin',
            'public_response_status': original['response']['http_status'],
        }
        report['records'].append(record)
        write_json(report_path, report)
        result = subprocess.run(command, input=multipart, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=40, check=False)
        record['completed_at_utc'] = now()
        record['curl_exit_code'] = result.returncode
        transport = json.loads(result.stdout) if result.stdout else {}
        # Keep request/response metadata only; no image bytes or OCR values in console.
        retained = {k: transport.get(k) for k in [
            'http_code', 'content_type', 'remote_ip', 'remote_port', 'local_ip',
            'ssl_verify_result', 'num_redirects', 'url_effective',
            'time_total', 'time_connect', 'time_appconnect', 'time_starttransfer',
            'size_upload', 'size_download', 'http_version', 'errormsg',
        ]}
        record['transport'] = retained
        if result.returncode != 0:
            record['phase'] = 'failed'
            record['transport_error'] = result.stderr.decode(errors='replace')[:1000]
        else:
            assert retained['remote_ip'] == origin_ip
            assert int(retained['ssl_verify_result']) == 0
            assert retained['num_redirects'] == 0
            raw = raw_path.read_bytes()
            header_text = header_path.read_text(errors='replace')
            assert not any(line.lower().startswith('cf-ray:') for line in header_text.splitlines())
            record['phase'] = 'complete'
            record['response'] = {
                'http_status': retained['http_code'],
                'content_type': retained['content_type'],
                'body_file': str(raw_path.relative_to(OUTPUT)),
                'headers_file': str(header_path.relative_to(OUTPUT)),
                'summary': body_summary(raw),
            }
        report['updated_at_utc'] = now()
        report['counts'] = dict(Counter(str(r.get('response', {}).get('http_status', r['phase']))
                                        for r in report['records']))
        write_json(report_path, report)
        summary = record.get('response', {}).get('summary', {})
        print(json.dumps({'id': row_id, 'phase': record['phase'],
                          'status': retained.get('http_code'), 'remote_ip': retained.get('remote_ip'),
                          'content_type': retained.get('content_type'),
                          'content_code': summary.get('content_code'),
                          'result_code': summary.get('result_code'),
                          'auto_confirm': summary.get('auto_confirm'),
                          'transport_error': retained.get('errormsg')}, ensure_ascii=False), flush=True)
        del image, multipart
        if result.returncode != 0:
            # Resolve an unavailable origin before submitting the other images.
            break

    print(json.dumps({'counts': report.get('counts'), 'recorded': len(report['records']),
                      'report': str(report_path)}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
