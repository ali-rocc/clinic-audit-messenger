from __future__ import annotations

import time
from datetime import date

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.directory import DoctorDirectory
from app.main import create_app
from app.messaging import GeneratedMessage
from app.raw_audits import RawAuditError, create_payload, payload_to_parsed_audit, progress_summary, replace_sample, update_sample
from app.raw_parsing import parse_raw_workbook
from tests.test_raw_workflow import RAW_FIXTURE
from tests.test_web import csrf_from, login_and_change_password, review_all_messages, confirm_all_patients


@pytest.fixture
def session(app_settings):
    app = create_app(app_settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        login_and_change_password(client)
        yield app, client, csrf_from(client.get('/'))


def add_messages(app, excluded=False):
    directory = DoctorDirectory(app.state.db)
    doctor = directory.match(next(d['canonical_ar'] for d in directory.list() if d['phone']))
    messages = [GeneratedMessage(doctor, doctor.canonical_ar, 'Review this message', 1, 'ready')]
    if excluded:
        messages.append(GeneratedMessage(None, 'Unmatched doctor', '', 1, 'unmatched'))
    return app.state.runs.add_active(1, 'test.xlsx', 'Sheet1', date(2026, 9, 1), date(2026, 9, 7),
                                     len(messages), messages, [])


def add_draft(app, complete=False):
    payload = create_payload(parse_raw_workbook(RAW_FIXTURE.read_bytes(), RAW_FIXTURE.name),
                             RAW_FIXTURE.name, 'doctor_period', 1)
    if complete:
        for sample in payload['samples']:
            update_sample(payload, sample['id'], {'progress': 'yes', 'consent': 'na', 'plan': 'no'})
    return app.state.raw_audits.create(1, payload)


def finalize(app, client, token):
    draft = add_draft(app, complete=True)
    confirm_all_patients(client, app, draft.id, token)
    response = client.post(f'/raw-audits/{draft.id}/finalize', data={'csrf_token': token}, follow_redirects=False)
    assert response.status_code == 303
    return app.state.raw_audits.get(draft.id, 1, True), response.headers['location']


def test_progress_counts_snapshot_answers_and_doctors():
    payload = create_payload(parse_raw_workbook(RAW_FIXTURE.read_bytes(), RAW_FIXTURE.name),
                             RAW_FIXTURE.name, 'doctor_day', 2)
    initial = progress_summary(payload)
    assert initial['selected'] == 96 and initial['total_doctors'] == 24
    assert initial['completed'] == initial['completed_doctors'] == initial['percent'] == 0
    first = payload['samples'][0]
    update_sample(payload, first['id'], {'progress': 'yes', 'consent': 'no'})
    assert progress_summary(payload)['completed'] == 0
    update_sample(payload, first['id'], {'plan': 'na'})
    partial = progress_summary(payload)
    assert partial['completed'] == 1 and partial['remaining'] == 95
    assert sum(d['completed'] for d in partial['doctors']) == 1
    # A later checklist setting is irrelevant; only the draft snapshot counts.
    for sample in payload['samples']:
        update_sample(payload, sample['id'], {'progress': 'no', 'consent': 'na', 'plan': 'yes'})
    assert progress_summary(payload)['completed_doctors'] == 24
    assert progress_summary(payload)['percent'] == 100
    payload['criteria'].append({'id': 'custom'})
    assert progress_summary(payload)['completed'] == 0
    for sample in payload['samples']:
        update_sample(payload, sample['id'], {'custom': 'na'})
    assert progress_summary(payload)['percent'] == 100
    replace_sample(payload, first['id'], 'Chart unavailable')
    assert progress_summary(payload)['remaining'] == 1
    payload['samples'] = []
    assert progress_summary(payload) == {'selected': 0, 'completed': 0, 'remaining': 0, 'percent': 0,
                                         'doctors': [], 'completed_doctors': 0, 'total_doctors': 0}
    with pytest.raises(RawAuditError, match='At least one sampled patient'):
        payload_to_parsed_audit(payload)


def test_review_gate_edit_reset_stale_version_partial_export(session):
    app, client, token = session
    run = add_messages(app, excluded=True)
    url = f'/runs/{run.id}'
    message = run.ready[0]
    endpoint = f'{url}/messages/{message.doctor.id}'
    assert client.post(url + '/export', data={'csrf_token': token}).status_code == 422
    reviewed = client.put(endpoint + '/review', headers={'X-CSRF-Token': token}, json={'reviewed': True, 'version': 1})
    assert reviewed.json()['can_export'] is True
    # Saving the same content preserves review.
    same = client.put(endpoint, headers={'X-CSRF-Token': token}, json={'message': message.message, 'version': 1})
    assert same.json()['reviewed'] is True and same.json()['version'] == 1
    changed = client.put(endpoint, headers={'X-CSRF-Token': token}, json={'message': 'Corrected message', 'version': 1})
    assert changed.json()['reviewed'] is False and changed.json()['version'] == 2
    assert client.put(endpoint + '/review', headers={'X-CSRF-Token': token}, json={'reviewed': True, 'version': 1}).status_code == 409
    assert client.put(endpoint, headers={'X-CSRF-Token': token}, json={'message': 'Stale edit', 'version': 1}).status_code == 409
    assert client.post(url + '/export', data={'csrf_token': token}).status_code == 422
    review_all_messages(client, app, url, token)
    assert client.post(url + '/export', data={'csrf_token': token}).status_code == 200
    assert app.state.runs.get(run.id, 1) is None


def test_review_auth_csrf_expiry_and_zero_ready(session):
    app, client, token = session
    run = add_messages(app)
    endpoint = f'/runs/{run.id}/messages/{run.ready[0].doctor.id}/review'
    body = {'reviewed': True, 'version': 1}
    assert client.put(endpoint, json=body).status_code == 403
    with TestClient(app) as stranger:
        stranger_token = csrf_from(stranger.get('/login'))
        assert stranger.put(endpoint, headers={'X-CSRF-Token': stranger_token}, json=body).status_code == 401
    run.user_id = 999
    assert client.put(endpoint, headers={'X-CSRF-Token': token}, json=body).status_code == 404
    run.user_id = 1
    run.messages[0].status = 'missing_phone'
    assert client.put(endpoint, headers={'X-CSRF-Token': token}, json=body).status_code == 404
    assert client.post(f'/runs/{run.id}/export', data={'csrf_token': token}).status_code == 422
    run.expires_at = time.time() - 1
    assert client.put(endpoint, headers={'X-CSRF-Token': token}, json=body).status_code == 404


def test_saved_progress_versions_persistence_and_corrections(session, app_settings):
    app, client, token = session
    draft, url = finalize(app, client, token)
    content_version = draft.payload.get('content_version', 1)
    old_expiry = draft.expires_at
    review_all_messages(client, app, url, token)
    assert client.post(url + '/export', data={'csrf_token': token}).status_code == 200
    retained = app.state.raw_audits.get(draft.id, 1, True)
    assert retained.export_state == 'exported'
    assert retained.payload['content_version'] == content_version
    assert retained.expires_at == old_expiry
    restarted = create_app(app_settings)
    assert restarted.state.raw_audits.get(draft.id, 1, True).export_state == 'exported'
    assert 'Last export' in client.get('/').text
    # Regeneration preserves the last export but never remembers confirmations.
    new_run = client.post(f'/raw-audits/{draft.id}/continue', data={'csrf_token': token}, follow_redirects=False)
    new_url = new_run.headers['location']
    run = app.state.runs.get(new_url.rsplit('/', 1)[-1], 1)
    assert run.reviewed_count == 0
    assert app.state.raw_audits.get(draft.id, 1, True).export_state == 'exported'
    review_all_messages(client, app, new_url, token)
    retained = app.state.raw_audits.get(draft.id, 1, True)
    sample = retained.payload['samples'][0]
    same = client.put(f'/raw-audits/{draft.id}/samples/{sample["id"]}', headers={'X-CSRF-Token': token},
                      json={'version': retained.revision, 'answers': {'plan': 'no'}})
    assert same.json()['export_state'] == 'exported'
    changed = client.put(f'/raw-audits/{draft.id}/answers', headers={'X-CSRF-Token': token},
                         json={'version': same.json()['version'], 'updates': [
                             {'sample_id': sample['id'], 'criterion_id': 'plan', 'value': 'yes'}]})
    assert changed.json()['export_state'] == 'outdated'
    assert changed.json()['progress']['remaining'] == 0
    assert client.post(new_url + '/export', data={'csrf_token': token}).status_code == 409
    assert 'Export needs updating' in client.get('/').text
    retained = app.state.raw_audits.get(draft.id, 1, True)
    assert retained.payload['content_version'] == content_version + 1
    assert retained.payload['last_export']['content_version'] == content_version
    assert retained.expires_at == old_expiry


@pytest.mark.parametrize('failure', ['generation', 'persistence'])
def test_export_failure_retains_review_and_allows_retry(session, monkeypatch, failure):
    app, client, token = session
    draft, url = finalize(app, client, token)
    review_all_messages(client, app, url, token)
    target, attribute = (main, 'export_run') if failure == 'generation' else (app.state.raw_audits, 'save')
    original = getattr(target, attribute)
    def fail(*args, **kwargs):
        raise RuntimeError('Simulated failure')
    monkeypatch.setattr(target, attribute, fail)
    assert client.post(url + '/export', data={'csrf_token': token}).status_code == 500
    assert app.state.raw_audits.get(draft.id, 1, True).export_state == 'pending'
    assert app.state.runs.get(url.rsplit('/', 1)[-1], 1).can_export
    monkeypatch.setattr(target, attribute, original)
    assert client.post(url + '/export', data={'csrf_token': token}).status_code == 200


def test_progress_responses_and_bilingual_templates(session):
    app, client, token = session
    draft = add_draft(app)
    sample = draft.payload['samples'][0]
    url = f'/raw-audits/{draft.id}'
    response = client.put(url + f'/samples/{sample["id"]}', headers={'X-CSRF-Token': token},
                          json={'version': draft.revision, 'answers': {'progress': 'yes', 'consent': 'no', 'plan': 'na'}})
    assert response.json()['progress']['completed'] == 1
    assert response.json()['progress']['completed_doctors'] == 1
    assert response.json()['progress']['remaining'] == 23
    # A rejected update leaves stored progress intact.
    invalid = client.put(url + f'/samples/{sample["id"]}', headers={'X-CSRF-Token': token},
                         json={'version': response.json()['version'], 'answers': {'unknown': 'yes'}})
    assert invalid.status_code == 422
    assert app.state.raw_audits.get(draft.id, 1, True).completed_count == 1
    for lang in ['en', 'ar']:
        page = client.get(url + '?lang=' + lang)
        assert page.status_code == 200
        assert 'id="completion-bar"' in page.text
        assert 'data-progress-doctor=' in page.text
        assert 'data-workflow-step="2" class="current"' in page.text
        if lang == 'ar':
            assert '<html lang="ar" dir="rtl">' in page.text
            assert 'التقدم حسب الطبيب' in page.text
    run = add_messages(app)
    page = client.get(f'/runs/{run.id}?lang=en')
    assert 'Provided in workbook' in page.text
    assert 'class="message-reviewed"' in page.text
