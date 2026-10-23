import csv
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from shadow_app.backfill_missing_results import discover, process, initialize_history, timestamp
from shadow_app.database.store import LocalStore


class MissingBackfillTests(unittest.TestCase):
    def test_apply_requires_verified_document_before_loading_credentials(self):
        from shadow_app.backfill_missing_results import main
        with patch('sys.argv', ['backfill_missing_results', '--apply']), \
                patch('shadow_app.backfill_missing_results.load_dotenv') as load, \
                patch('sys.stderr'):
            with self.assertRaises(SystemExit) as failure:
                main()
            self.assertEqual(2, failure.exception.code)
            load.assert_not_called()

    def test_frozen_provider_settings_are_copied(self):
        from shadow_app.backfill_missing_results import build_provider, FullResultProvider
        with patch.dict('os.environ', {
            'SHADOW_SSA_URL': 'https://example.com/ocr',
            'SHADOW_SSA_RETRIES': '2',
            'SHADOW_SSA_FORM_JSON': '{"ssa_mode":false,"extract_face":true}',
        }, clear=True):
            provider = build_provider('SHADOW_SSA', 'shadow')
        self.assertIsInstance(provider, FullResultProvider)
        self.assertEqual(provider.retries, 0)
        self.assertEqual(provider.form, {'ssa_mode': True, 'extract_face': True})

    def test_discovery_and_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = 'shadow/123_tx_attempt.bin'
            with zipfile.ZipFile(root / 'a.zip', 'w') as z:
                z.writestr('123/tx/shadow_123_tx_attempt.bin.enc', b'encrypted')
            with zipfile.ZipFile(root / 'b.zip', 'w') as z:
                z.writestr('123/unknown/shadow_123_tx_attempt.bin.enc', b'encrypted')
            with (root / 'manifest.csv').open('w') as f:
                writer = csv.writer(f)
                writer.writerow(['key', 'last_modified'])
                writer.writerow([key, '2026-10-01 09:02:00+00:00'])
            rows, unknown = discover([root])
            self.assertEqual(unknown, [])
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]['created_at'].startswith('2026-10-01 18:02:00'))
            store = LocalStore(root / 'shadow.db')
            initialize_history(store)

            class Provider:
                calls = 0
                def request(self, image, filename, row, callback):
                    self.calls += 1
                    callback({'elapsed_ms': 42, 'http_status': 200})
                    return {'success': True, 'data': {'user_name': 'TEST', 'id_real': False}}
            providers = {'ekyc': Provider(), 'shadow': Provider()}
            with patch('shadow_app.backfill_missing_results.decrypt_image', return_value=b'image'):
                process(store, rows[0], providers, 1024)
                process(store, rows[0], providers, 1024)
            self.assertEqual([p.calls for p in providers.values()], [1, 1])
            with store.connect() as db:
                row = db.execute('SELECT * FROM shadow_results').fetchone()
                self.assertIn('TEST', row['ekyc_result'])
                self.assertIn('id_real', row['shadow_result'])
                self.assertEqual(row['ekyc_provider_elapsed_ms'], 42)

    def test_missing_timestamp_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'shadow_123_tx_attempt.bin.enc').write_bytes(b'x')
            rows, unknown = discover([root])
            self.assertFalse(rows)
            self.assertEqual(unknown, ['shadow/123_tx_attempt.bin'])

    def test_existing_request_not_claimed(self):
        from shadow_app.backfill_missing_results import claim
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(Path(tmp) / 'shadow.db')
            initialize_history(store)
            store.upsert_results([dict(id='original', customer_id='123', transaction_id='tx',
                                       attempt_id='attempt', created_at='2026-10-02 00:00:00')])
            self.assertFalse(claim(store, dict(id='image-backfill:test', customer_id='123',
                                               transaction_id='tx', attempt_id='attempt'), 'ekyc'))

    def test_kst_boundary(self):
        self.assertEqual(timestamp('2026-10-01 18:01:00'),
                         timestamp('2026-10-01T09:01:00Z'))
