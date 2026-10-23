"""Recover missing request rows from downloaded Shadow images (local SQLite only)."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sqlite3
import time
import zipfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from shadow_app.backfill_ssa import (
    ROOT, ProviderSettings, ProviderRequestError, image_filename, read_encrypted_locator,
)
from shadow_app.database.store import LocalStore
from shadow_app.images.decrypt import decrypt_image

KST = ZoneInfo('Asia/Seoul')


def timestamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return (dt.replace(tzinfo=KST) if dt.tzinfo is None else dt).astimezone(KST)


def discover(roots):
    """Use object timestamps in manifests, never ZIP creation/download time."""
    dates, images = {}, {}
    for root in roots:
        for path in sorted(root.rglob('*.csv')):
            with path.open(encoding='utf-8-sig', newline='') as stream:
                for row in csv.DictReader(stream):
                    if row.get('key', '').startswith('shadow/') and row.get('last_modified'):
                        key = row['key']
                        dt = timestamp(row['last_modified'])
                        if key in dates and dates[key] != dt:
                            raise ValueError(f'Conflicting object timestamps: {key}')
                        dates[key] = dt
        for path in sorted(root.rglob('*')):
            if not path.is_file():
                continue
            if path.suffix == '.zip':
                with zipfile.ZipFile(path) as archive:
                    entries = [(i.filename, f'{path.resolve()} :: {i.filename}')
                               for i in archive.infolist() if not i.is_dir()]
            elif path.name.startswith('shadow_') and path.suffix == '.enc':
                entries = [(path.name, str(path.resolve()))]
            else:
                continue
            for name, locator in entries:
                base = name.rsplit('/', 1)[-1]
                if base.startswith('shadow_') and base.endswith('.enc'):
                    key = 'shadow/' + base[len('shadow_'):-len('.enc')]
                    images.setdefault(key, locator)
    rows, unknown = [], []
    for key, locator in sorted(images.items()):
        parts = key.split('/', 1)[1].split('_', 2)
        if len(parts) != 3 or not parts[0].isdigit():
            unknown.append(key)
            continue
        if key not in dates:
            unknown.append(key)
            continue
        rows.append(dict(id='image-backfill:' + hashlib.sha256(key.encode()).hexdigest(),
                         customer_id=parts[0], transaction_id=parts[1],
                         attempt_id=parts[2].rsplit('.', 1)[0], s3_image_url=key,
                         created_at=dates[key].strftime('%Y-%m-%d %H:%M:%S.%f'),
                         local_image_path=locator, requested_operations='OCR_SSA'))
    return rows, unknown


class FullResultProvider(ProviderSettings):
    def extract_fields(self, payload):
        if not isinstance(payload, dict):
            raise ValueError('Expected JSON object')
        return payload

    def success_metadata(self, fields):
        return {}  # Full OCR values are stored only in the result column.


def build_provider(prefix, name):
    provider = FullResultProvider.from_env(prefix, name)
    provider = replace(provider, retries=0, form={**provider.form, 'ssa_mode': True})
    provider.validate()
    return provider


def initialize_history(store):
    with store.connect() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS image_result_backfill_calls (
            row_id TEXT NOT NULL, provider TEXT NOT NULL, status TEXT NOT NULL,
            elapsed_ms INTEGER, http_status INTEGER, error_type TEXT, updated_at TEXT NOT NULL,
            PRIMARY KEY(row_id, provider))''')


def claim(store, row, provider):
    """Commit before HTTP: interrupted/failed calls are never automatically repeated."""
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        other = db.execute('SELECT id FROM shadow_results WHERE customer_id=? AND '
                           'transaction_id=? AND attempt_id=? AND id<>?',
                           (row['customer_id'], row['transaction_id'], row['attempt_id'], row['id'])).fetchone()
        if other:
            return False
        now = datetime.now(timezone.utc).isoformat()
        db.execute('INSERT OR IGNORE INTO shadow_results '
                   '(id,customer_id,transaction_id,attempt_id,s3_image_url,created_at,'
                   'local_image_path,requested_operations,synced_at,customer_name) '
                   'VALUES(?,?,?,?,?,?,?,?,?,(SELECT customer_name FROM shadow_configs WHERE customer_id=?))',
                   tuple(row[k] for k in ('id','customer_id','transaction_id','attempt_id',
                                         's3_image_url','created_at','local_image_path','requested_operations'))
                   + (now, row['customer_id']))
        cursor = db.execute('INSERT OR IGNORE INTO image_result_backfill_calls '
                            '(row_id,provider,status,updated_at) VALUES(?,?,?,?)',
                            (row['id'], provider, 'started', now))
        return cursor.rowcount == 1


def process(store, row, providers, max_bytes):
    # Verify/decrypt before claiming; bad images can be repaired without consuming a call.
    image = decrypt_image(read_encrypted_locator(row['local_image_path'], max_bytes),
                          os.environ.get('DB_HEX_SECRET_KEY', ''))
    failed = False
    for name, provider in providers.items():
        if not claim(store, row, name):
            continue
        event = {}
        try:
            payload = provider.request(image, image_filename(row['id'], image), row,
                                       lambda detail: event.update(detail))
            status = 'succeeded'
        except ProviderRequestError:
            status = 'failed'
            failed = True
            payload = {'success': False, 'message': 'Backfill provider request failed',
                       'backfill_error': event.get('error_type', 'unknown')}
        column = 'ekyc_result' if name == 'ekyc' else 'shadow_result'
        elapsed = 'ekyc_provider_elapsed_ms' if name == 'ekyc' else 'shadow_provider_elapsed_ms'
        with store.connect() as db:
            db.execute(f'UPDATE shadow_results SET {column}=?,{elapsed}=? WHERE id=?',
                       (json.dumps(payload, ensure_ascii=False), event.get('elapsed_ms'), row['id']))
            db.execute('UPDATE image_result_backfill_calls SET status=?,elapsed_ms=?,http_status=?,'
                       'error_type=?,updated_at=? WHERE row_id=? AND provider=?',
                       (status, event.get('elapsed_ms'), event.get('http_status'), event.get('error_type'),
                        datetime.now(timezone.utc).isoformat(), row['id'], name))
        print(json.dumps({'id': row['id'], 'provider': name, 'status': status}))
    return failed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', default=str(ROOT / '.env'))
    parser.add_argument('--local-db')
    parser.add_argument('--image-dir', action='append', help='repeat for additional backup roots')
    parser.add_argument('--since', default='2026-10-01 18:01:00', help='exclusive KST lower bound')
    parser.add_argument('--until', help='exclusive KST upper bound')
    parser.add_argument('--customer-id', action='append', default=[])
    parser.add_argument('--limit', type=int)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--document', choices=['passport_overseas'],
                        help='assert the selected image batch contains only overseas passports')
    parser.add_argument('--delay', type=float, default=0.2)
    parser.add_argument('--max-image-mib', type=int, default=20)
    args = parser.parse_args()
    if (args.limit is not None and args.limit < 1) or not 0 <= args.delay < float('inf') or args.max_image_mib < 1:
        parser.error('Invalid limit/delay/image size')
    if args.apply and args.document != 'passport_overseas':
        parser.error('--apply requires --document passport_overseas and a verified overseas-passport batch')
    load_dotenv(args.env_file, override=False, interpolate=False)
    data = Path(os.environ.get('APP_DATA_DIR', os.environ.get('DATA_DIR', './data')))
    path = Path(args.local_db or os.environ.get('LOCAL_DB_PATH', data / 'shadow.db'))
    if not path.is_file():
        parser.error(f'Local database not found: {path}')
    roots = [Path(p) for p in (args.image_dir or [str(data / 'images'), os.environ.get('LEGACY_IMAGE_DIR', './download')])]
    rows, unknown = discover(roots)
    with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
        existing = set(db.execute('SELECT customer_id,transaction_id,attempt_id FROM shadow_results '
                                  "WHERE id NOT LIKE 'image-backfill:%'"))
    rows = [r for r in rows if timestamp(r['created_at']) > timestamp(args.since)
            and (not args.until or timestamp(r['created_at']) < timestamp(args.until))
            and (not args.customer_id or r['customer_id'] in args.customer_id)
            and (r['customer_id'], r['transaction_id'], r['attempt_id']) not in existing]
    rows.sort(key=lambda r: (r['created_at'], r['id']))
    if args.limit:
        rows = rows[:args.limit]
    print(json.dumps({'mode': 'apply' if args.apply else 'list_only', 'candidates': len(rows),
                      'unresolved_images': len(unknown), 'unresolved_keys': unknown,
                      'ids': [r['id'] for r in rows]}, ensure_ascii=False))
    if not args.apply:
        return int(bool(unknown))
    providers = {}
    for name, prefix in [('ekyc', 'QURAM_SSA'), ('shadow', 'SHADOW_SSA')]:
        providers[name] = build_provider(prefix, name)
    store = LocalStore(path)
    initialize_history(store)
    failed = bool(unknown)
    for row in rows:
        try:
            failed = process(store, row, providers, args.max_image_mib * 1024 * 1024) or failed
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
            # Database errors intentionally abort instead of repeating an unrecorded call.
            print(json.dumps({'id': row['id'], 'status': 'image_failed', 'error_type': type(exc).__name__}))
            failed = True
        if args.delay:
            time.sleep(args.delay)
    with store.connect() as db:
        incomplete = db.execute("SELECT COUNT(*) FROM image_result_backfill_calls WHERE status<>'succeeded'").fetchone()[0]
    print(json.dumps({'incomplete_calls': incomplete}))
    return int(failed or incomplete > 0)


if __name__ == '__main__':
    raise SystemExit(main())
