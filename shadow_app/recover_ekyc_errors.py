"""Explicit one-time replay of generic eKYC backfill failures against lb1."""
import argparse
import json
import mimetypes
import os
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from shadow_app.backfill_missing_results import build_provider
from shadow_app.backfill_ssa import encode_multipart, image_filename, read_encrypted_locator, render_form
from shadow_app.images.decrypt import decrypt_image

URL = 'https://lb1.useb.co.kr/ocr/passport-overseas'
MARKER = 'Backfill provider request failed'


def eligible(value):
    try:
        payload = json.loads(value or '{}')
        return isinstance(payload, dict) and payload.get('message') == MARKER
    except (ValueError, TypeError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local-db', default='/data/shadow.db')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    db = sqlite3.connect(args.local_db, timeout=30)
    db.row_factory = sqlite3.Row
    rows = [dict(r) for r in db.execute("SELECT r.* FROM shadow_results r JOIN image_result_backfill_calls h ON h.row_id=r.id AND h.provider='ekyc' WHERE h.status='failed' ORDER BY r.created_at,r.id") if eligible(r['ekyc_result'])]
    print(json.dumps({'eligible': len(rows), 'url': URL, 'apply': args.apply}), flush=True)
    if not args.apply:
        return
    # SQLite backup includes committed WAL contents. Preserve all original results.
    backup = str(Path(args.local_db).with_name('shadow.before-ekyc-lb1-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.db'))
    with sqlite3.connect(backup) as destination:
        db.backup(destination)
    print(json.dumps({'backup': backup}), flush=True)
    db.execute('CREATE TABLE IF NOT EXISTS ekyc_lb1_recovery (row_id TEXT PRIMARY KEY, status TEXT NOT NULL, at TEXT NOT NULL, http_status INTEGER, elapsed_ms INTEGER, original_result TEXT NOT NULL, response_json TEXT, error_type TEXT)')
    db.commit()
    provider = build_provider('QURAM_SSA', 'ekyc')
    counts = {'updated': 0, 'skipped': 0, 'unresolved': 0}
    for row in rows:
        if db.execute('SELECT 1 FROM ekyc_lb1_recovery WHERE row_id=?', (row['id'],)).fetchone():
            counts['skipped'] += 1
            continue
        # Prepare image/auth before claiming. No OCR request is made if preparation fails.
        try:
            image = decrypt_image(read_encrypted_locator(row['local_image_path'], 50 * 1024 * 1024), os.environ.get('DB_HEX_SECRET_KEY', ''))
            filename = image_filename(row['id'], image)
            body, boundary = encode_multipart(provider.file_field, filename, image, mimetypes.guess_type(filename)[0] or 'application/octet-stream', render_form({**provider.form, 'ssa_mode': True}, row))
            headers = {str(k): str(v) for k, v in provider.headers.items()}
            if not any(k.lower() == 'authorization' for k in headers):
                token = provider.bearer_token or (provider.token_provider.token(row.get('customer_id')) if provider.token_provider else '')
                if token:
                    headers['Authorization'] = 'Bearer ' + token
            headers.update({'Content-Type': 'multipart/form-data; boundary=' + boundary, 'Accept': 'application/json', 'User-Agent': 'shadow-ekyc-error-recovery/1.0'})
        except Exception as exc:
            counts['unresolved'] += 1
            print(json.dumps({'id': row['id'], 'preparation_error': type(exc).__name__}), flush=True)
            continue
        with db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT ekyc_result FROM shadow_results WHERE id=?', (row['id'],)).fetchone()
            if not current or current[0] != row['ekyc_result']:
                counts['skipped'] += 1
                continue
            claimed = db.execute('INSERT OR IGNORE INTO ekyc_lb1_recovery(row_id,status,at,original_result) VALUES(?,?,?,?)', (row['id'], 'started', datetime.now(timezone.utc).isoformat(), row['ekyc_result'])).rowcount
        if not claimed:
            counts['skipped'] += 1
            continue
        started = time.monotonic()
        status, payload, error = None, None, None
        try:
            request = urllib.request.Request(URL, data=body, headers=headers, method='POST')
            try:
                response = urllib.request.urlopen(request, timeout=provider.timeout_seconds)
            except urllib.error.HTTPError as exc:
                response = exc  # Read and preserve JSON bodies even on 4xx/5xx.
            with response:
                status = response.code
                raw = response.read(2 * 1024 * 1024 + 1)
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not payload or len(raw) > 2 * 1024 * 1024:
                raise ValueError('Expected bounded JSON object')
            # A gateway/auth failure must not masquerade as a recovered OCR result.
            if status not in (200, 400, 422):
                error = 'unexpected_http_status'
            metadata = payload.get('result')
            code = metadata.get('code') if isinstance(metadata, dict) else payload.get('error_code')
            if not error and status >= 400 and not code:
                error = 'missing_error_code'
        except Exception as exc:
            error = type(exc).__name__
        elapsed = round((time.monotonic() - started) * 1000)
        serialized = json.dumps(payload, ensure_ascii=False) if payload is not None else None
        with db:
            changed = 0
            if not error:
                changed = db.execute('UPDATE shadow_results SET ekyc_result=?,ekyc_provider_elapsed_ms=? WHERE id=? AND ekyc_result=?', (serialized, elapsed, row['id'], row['ekyc_result'])).rowcount
            outcome = 'updated' if changed else 'unresolved'
            db.execute('UPDATE ekyc_lb1_recovery SET status=?,at=?,http_status=?,elapsed_ms=?,response_json=?,error_type=? WHERE row_id=?', (outcome, datetime.now(timezone.utc).isoformat(), status, elapsed, serialized, error, row['id']))
        counts[outcome] += 1
        print(json.dumps({'id': row['id'], 'status': outcome, 'http_status': status, 'error_type': error, 'progress': counts}), flush=True)
    print(json.dumps({'complete': True, **counts}), flush=True)


if __name__ == '__main__':
    main()
