"""Fill missing Shadow OCR fields for explicitly selected SQLite rows."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from shadow_app.backfill_missing_results import build_provider
from shadow_app.backfill_ssa import image_filename, read_encrypted_locator, ROOT
from shadow_app.images.decrypt import decrypt_image
from shadow_app.responses import fill_missing_ocr, response_data, response_state, populated_ocr

PRIMARY_OCR = ('mrz1', 'mrz2', 'passport_no', 'passportNo', 'birth_date', 'birthDate')


def repair_result(original: str, payload: dict) -> tuple[str, list[str]]:
    if response_state(payload) != 'success':
        raise ValueError('OCR response is not successful')
    if not any(populated_ocr(response_data(payload).get(k)) for k in PRIMARY_OCR):
        raise ValueError('OCR response has no passport OCR fields')
    result = json.loads(original) if original else {}
    if not isinstance(result, dict):
        raise ValueError('Stored response must be a JSON object')
    changed = fill_missing_ocr(result, payload)
    # The successful retry now represents this provider's current OCR response.
    if isinstance(result.get('result'), dict):
        result['result'] = payload.get('result', {'code': 'G0001'})
    else:
        result['success'] = True
    return json.dumps(result, ensure_ascii=False), changed


def repaired_errors(original: str | None) -> str:
    errors = json.loads(original or '[]')
    if not isinstance(errors, list):
        raise ValueError('Stored errors must be an array')
    return json.dumps([e for e in errors if not isinstance(e, dict) or e.get('stage') != 'SHADOW_PROVIDER'], ensure_ascii=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local-db', default='/data/shadow.db')
    parser.add_argument('--row-id', action='append', required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    load_dotenv(ROOT / '.env', override=False)
    path = Path(args.local_db)
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    rows = []
    for row_id in dict.fromkeys(args.row_id):
        row = db.execute('SELECT * FROM shadow_results WHERE id=?', (row_id,)).fetchone()
        if row is None or not row['local_image_path']:
            raise ValueError(f'Missing row/image: {row_id}')
        rows.append(dict(row))
    print(json.dumps({'selected': [r['id'] for r in rows], 'apply': args.apply}), flush=True)
    if not args.apply:
        return
    backup = path.with_name('shadow.before-shadow-ocr-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.db')
    with sqlite3.connect(backup) as destination:
        db.backup(destination)
    print(json.dumps({'backup': str(backup)}), flush=True)
    provider = build_provider('SHADOW_SSA', 'shadow')
    failed = 0
    for row in rows:
        try:
            current_data = response_data(json.loads(row['shadow_result'] or '{}'))
            if all(populated_ocr(current_data.get(k)) for k in ('mrz1', 'mrz2')) and any(populated_ocr(current_data.get(k)) for k in ('passport_no', 'passportNo')):
                print(json.dumps({'id': row['id'], 'status': 'already_complete'}), flush=True)
                continue
            image = decrypt_image(read_encrypted_locator(row['local_image_path'], 20 * 1024 * 1024), os.environ.get('DB_HEX_SECRET_KEY', ''))
            event = {}
            payload = provider.request(image, image_filename(row['id'], image), row, lambda e: event.update(e))
            serialized, changed = repair_result(row['shadow_result'], payload)
            errors = repaired_errors(row['error_details'])
            with db:
                updated = db.execute('UPDATE shadow_results SET shadow_result=?,error_details=?,shadow_provider_elapsed_ms=? WHERE id=? AND shadow_result IS ? AND error_details IS ? AND transaction_id IS ? AND attempt_id IS ?', (serialized, errors, event.get('elapsed_ms'), row['id'], row['shadow_result'], row['error_details'], row['transaction_id'], row['attempt_id'])).rowcount
                if updated != 1:
                    raise RuntimeError('Row changed during request; nothing overwritten')
            print(json.dumps({'id': row['id'], 'status': 'saved', 'fields': changed, 'http': event.get('http_status')}), flush=True)
        except Exception as exc:
            failed += 1
            print(json.dumps({'id': row['id'], 'status': 'failed', 'type': type(exc).__name__}), flush=True)
    print(json.dumps({'total': len(rows), 'failed': failed}), flush=True)
    db.close()
    if failed:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
