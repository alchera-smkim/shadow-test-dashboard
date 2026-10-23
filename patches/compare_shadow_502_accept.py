"""One controlled replay of row 3809 with no explicit Accept header."""
import json
from pathlib import Path
import urllib.request
import uuid

from replay_shadow_502 import (
    DASHBOARD, ENDPOINT, OUTPUT, NoRedirects, body_summary, dashboard_catalog,
    encode_multipart, http, load_manifest, now, private_write, write_json,
)


def main():
    report = json.loads((OUTPUT / 'report.json').read_text())
    baseline = next(row for row in report['records'] if row['production_result_id'] == '3809')
    original = next(row for row in load_manifest() if row['production_result_id'] == '3809')
    opener = urllib.request.build_opener(NoRedirects())
    assert '3809' in dashboard_catalog(opener, [original])
    image_meta, image = http(opener, urllib.request.Request(DASHBOARD + '/api/images/3809'))
    assert image_meta['http_status'] == 200
    import hashlib
    assert hashlib.sha256(image).hexdigest() == baseline['image']['sha256']
    body, boundary = encode_multipart('image', 'shadow-image', image,
                                     'application/octet-stream', {'ssa_mode': 'true'})
    correlation = str(uuid.uuid4())
    request = urllib.request.Request(ENDPOINT, data=body, method='POST', headers={
        'Content-Type': f'multipart/form-data; boundary={boundary}',
        'Accept-Encoding': 'identity', 'User-Agent': 'shadow-502-replay/2026-10-19',
        'X-Correlation-Id': correlation,
    })
    assert not request.has_header('Accept')
    started = now()
    meta, raw = http(opener, request)
    private_write(OUTPUT / 'responses/3809-no-accept.body', raw)
    write_json(OUTPUT / 'responses/3809-no-accept.headers.json', meta)
    result = {'production_result_id': '3809', 'attempt_id': original['attempt_id'],
              'image_sha256': baseline['image']['sha256'],
              'comparison': 'Accept application/json versus no explicit Accept header',
              'baseline_response': baseline['response'],
              'request_correlation_id': correlation, 'request_at_utc': started,
              'accept_header_present': False, 'completed_at_utc': now(),
              'response': {**meta, 'summary': body_summary(raw),
                           'body_file': 'responses/3809-no-accept.body',
                           'headers_file': 'responses/3809-no-accept.headers.json'},
              'note': 'Original WebClient code did not explicitly set Accept; exact historical wire headers were not retained.'}
    write_json(OUTPUT / 'accept-comparison.json', result)
    print(json.dumps({'id': '3809', 'accept': 'absent', 'status': meta['http_status'],
                      'headers': {k: v for k, v in meta['headers'] if k.lower() in {'content-type','server','cf-ray','x-correlation-id'}},
                      'summary': body_summary(raw)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
