"""First-use smoke test for an isolated, empty server at loopback port 8000.

Run inside a disposable container with --network none. This creates a synthetic
administrator workflow and changes its password; never run against a live app.
Uses only runtime dependencies and the Python standard library.
"""
import http.cookiejar
import io
import json
import os
import re
import secrets
import urllib.parse
import urllib.request
from datetime import datetime

from openpyxl import Workbook, load_workbook


def main():
    jar = http.cookiejar.CookieJar()
    client = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), urllib.request.ProxyHandler({}))
    base = "http://127.0.0.1:8000"

    def get(path):
        return client.open(base + path, timeout=20).read()

    def form(path, **values):
        return client.open(base + path, urllib.parse.urlencode(values).encode(), timeout=20)

    def token(page):
        return re.search(rb'name="csrf_token" value="([^"]+)"', page).group(1).decode()

    assert json.loads(get('/health'))['status'] == 'ok'
    csrf = token(get('/login'))
    response = form('/login', csrf_token=csrf, username='admin', password=os.environ['APP_INITIAL_ADMIN_PASSWORD'])
    assert response.url.endswith('/change-password')
    csrf = token(response.read())
    password = 'Demo1!' + secrets.token_urlsafe(24)
    response = form('/change-password', csrf_token=csrf, password=password, confirm=password)
    assert response.url == base + '/'
    csrf = token(get('/admin/doctors/new'))
    response = form('/admin/doctors/new', csrf_token=csrf, canonical_ar='Demo Doctor', first_name='Demo',
                    last_name='Doctor', salutation='Dr. Demo', phone='+12025550100', export_order='1', active='on')
    assert response.url.endswith('/admin/doctors')
    workbook = Workbook()
    workbook.active.append(['Treated', 'Clinic', 'Exit', 'Entry', 'Calling', 'Reception', 'File', 'Patient'])
    workbook.active.append(['Demo Doctor', '', '', '', '', '', 'Doctor name', ''])
    workbook.active.append(['Yes', 'Example Clinic', datetime(2026, 1, 5, 12), '', '', '', 'DEMO-001', 'Synthetic Patient'])
    buffer = io.BytesIO()
    workbook.save(buffer)
    boundary = 'synthetic-' + secrets.token_hex(16)
    parts = []
    for name, value in {'csrf_token': csrf, 'sampling_unit': 'doctor_period', 'sample_size': '1'}.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="raw_file"; filename="synthetic.xlsx"\r\nContent-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n'.encode(),
                  buffer.getvalue(), f'\r\n--{boundary}--\r\n'.encode()])
    request = urllib.request.Request(base + '/raw-audits', b''.join(parts),
                                     {'Content-Type': 'multipart/form-data; boundary=' + boundary})
    response = client.open(request, timeout=20)
    draft = urllib.parse.urlparse(response.url).path
    assert draft.startswith('/raw-audits/')
    sample = re.search(rb'data-sample-id="([^"]+)"', response.read()).group(1).decode()

    def put(path, values):
        request = urllib.request.Request(base + path, json.dumps(values).encode(),
            {'Content-Type': 'application/json', 'X-CSRF-Token': csrf}, method='PUT')
        with client.open(request, timeout=20) as response:
            assert response.status == 200

    put(draft + '/samples/' + sample, {'progress': 'yes', 'consent': 'na', 'plan': 'no', 'version': 1})
    put(draft + '/samples/' + sample + '/first-check', {'version': 2, 'request_id': 'synthetic-container-check'})
    response = form(draft + '/finalize', csrf_token=csrf)
    run = urllib.parse.urlparse(response.url).path
    assert run.startswith('/runs/')
    put(run + '/messages/1/review', {'reviewed': True, 'version': 1})
    response = form(run + '/export', csrf_token=csrf)
    sheet = load_workbook(io.BytesIO(response.read())).active
    assert sheet.max_row == 2 and sheet.max_column == 4
    assert sheet['A2'].value == '+12025550100'
    assert 'DEMO-001' in sheet['D2'].value
    print('PASS: HTTP health, login, password change, new doctor, raw upload, answers, first check, review, and Excel export.')


if __name__ == '__main__':
    main()
