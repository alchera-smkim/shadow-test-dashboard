"""Serve a localhost-only dashboard preview with synthetic data and images."""
from __future__ import annotations

import argparse
import html
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from .generator import records_from_rows, render
from .preview_samples import sample_configs, sample_rows


def create_preview_server(port=8766):
    records = records_from_rows(sample_rows())
    by_id = {row['id']: row for row in records}
    dashboard = render(records).replace('<main class="wrap">',
        '<main class="wrap"><div class="preview-banner">로컬 미리보기 · 모든 결과·설정·이미지는 합성 데이터입니다.</div>').encode()
    status = json.dumps({'records': len(records), 'newest_created_at': max(r['created'] for r in records),
                         'configs': sample_configs(), 'configs_synced_at': '2026-10-06 11:00:00',
                         'preview': True}, ensure_ascii=False).encode()

    class PreviewHandler(BaseHTTPRequestHandler):
        def send(self, code, mime, body):
            self.send_response(code)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if 'download=1' in self.path:
                self.send_header('Content-Disposition', 'attachment; filename="synthetic-document.svg"')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = unquote(urlsplit(self.path).path)
            if path in ('/', '/index.html'):
                self.send(200, 'text/html; charset=utf-8', dashboard)
            elif path == '/api/status':
                self.send(200, 'application/json; charset=utf-8', status)
            elif path == '/healthz':
                self.send(200, 'application/json', b'{"status":"ok","preview":true}')
            elif path.startswith('/api/images/') and path.rsplit('/', 1)[-1] in by_id:
                row = by_id[path.rsplit('/', 1)[-1]]
                label = html.escape(row['documentLabel'])
                image = f'''<svg xmlns="http://www.w3.org/2000/svg" width="820" height="480" viewBox="0 0 820 480">
<rect width="820" height="480" rx="30" fill="#e6eff7"/><rect x="28" y="28" width="764" height="424" rx="22" fill="white" stroke="#afc5d8"/>
<text x="60" y="85" fill="#087f88" font-family="sans-serif" font-size="28" font-weight="bold">{label} · SAMPLE</text>
<rect x="60" y="125" width="165" height="210" rx="14" fill="#d7e6f2"/>
<circle cx="143" cy="193" r="36" fill="#91afc6"/><path d="M90 290q0-70 53-70t53 70" fill="#91afc6"/>
<text x="265" y="165" fill="#253f54" font-family="sans-serif" font-size="24">SAMPLE USER</text>
<text x="265" y="215" fill="#60758a" font-family="sans-serif" font-size="20">DEMO-{row['id']}</text>
<text x="265" y="265" fill="#60758a" font-family="sans-serif" font-size="20">SYNTHETIC DOCUMENT</text>
<text x="60" y="400" fill="#a96000" font-family="sans-serif" font-size="20">미리보기용 이미지 · 실제 신분증이 아닙니다</text></svg>'''.encode()
                self.send(200, 'image/svg+xml; charset=utf-8', image)
            else:
                self.send(404, 'text/plain; charset=utf-8', b'Not found')

        def log_message(self, *_):
            pass

    return ThreadingHTTPServer(('127.0.0.1', port), PreviewHandler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8766)
    args = parser.parse_args()
    server = create_preview_server(args.port)
    print(f'Synthetic preview: http://127.0.0.1:{server.server_port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
