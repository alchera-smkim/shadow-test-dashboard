import io
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from shadow_app.recover_ekyc_errors import main, MARKER, URL


class RecoveryTests(unittest.TestCase):
    def test_http_error_body_is_saved_and_replay_is_not_duplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'shadow.db'
            original = json.dumps({'success': False, 'message': MARKER})
            with sqlite3.connect(path) as db:
                db.executescript('CREATE TABLE shadow_results(id TEXT PRIMARY KEY,ekyc_result TEXT,shadow_result TEXT,local_image_path TEXT,customer_id TEXT,created_at TEXT,ekyc_provider_elapsed_ms INTEGER); CREATE TABLE image_result_backfill_calls(row_id TEXT,provider TEXT,status TEXT);')
                db.executemany('INSERT INTO shadow_results VALUES(?,?,?,?,?,?,?)', [('failed', original, 'unchanged', 'image.enc', '1', '2026-10-01', None), ('success', '{"success":true}', 'unchanged', 'image.enc', '1', '2026-10-01', None)])
                db.executemany('INSERT INTO image_result_backfill_calls VALUES(?,?,?)', [('failed', 'ekyc', 'failed'), ('success', 'ekyc', 'succeeded')])
            provider = SimpleNamespace(file_field='image', form={}, headers={}, bearer_token='test', token_provider=None, timeout_seconds=30)
            payload = {'success': False, 'error_code': 'O003', 'message': 'Requested ID type is invalid'}
            error = urllib.error.HTTPError(URL, 400, 'Bad Request', {}, io.BytesIO(json.dumps(payload).encode()))
            with patch('sys.argv', ['recover', '--local-db', str(path), '--apply']), patch('shadow_app.recover_ekyc_errors.build_provider', return_value=provider), patch('shadow_app.recover_ekyc_errors.read_encrypted_locator', return_value=b'encrypted'), patch('shadow_app.recover_ekyc_errors.decrypt_image', return_value=b'image'), patch('shadow_app.recover_ekyc_errors.urllib.request.urlopen', side_effect=error) as request, patch('builtins.print'):
                main()
                main()
            self.assertEqual(1, request.call_count)
            self.assertEqual(URL, request.call_args.args[0].full_url)
            with sqlite3.connect(path) as db:
                value, shadow = db.execute("SELECT ekyc_result,shadow_result FROM shadow_results WHERE id='failed'").fetchone()
                self.assertEqual(payload, json.loads(value))
                self.assertEqual('unchanged', shadow)
                self.assertEqual('{"success":true}', db.execute("SELECT ekyc_result FROM shadow_results WHERE id='success'").fetchone()[0])
                self.assertEqual(('updated', 400, original), db.execute('SELECT status,http_status,original_result FROM ekyc_lb1_recovery').fetchone())


if __name__ == '__main__':
    unittest.main()
