from __future__ import annotations

import copy
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

from app import first_checks
from app.database import Database, SCHEMA, utcnow
from app.main import create_app
from app.performance import PerformanceRepository
from app.raw_audits import RawAuditError, bulk_update_samples, replace_sample, update_sample
from tests.test_progress_tracker import session, add_draft
from tests.test_web import confirm_all_patients, review_all_messages


def tracked_payload(doctor_ids):
    return {'first_check_version': 1, 'status': 'in_progress',
            'criteria': [{'id': 'custom', 'label_en': 'Custom check', 'label_ar': 'بند مخصص', 'position': 1}],
            'samples': [{'id': f'{doctor}-{i}', 'doctor_id': doctor, 'answers': {'custom': value}}
                        for doctor, values in doctor_ids.items() for i, value in enumerate(values)],
            'period_start': date.today().isoformat(), 'period_end': date.today().isoformat(),
            'finalized_at': utcnow(), 'correction_deadline': (datetime.now(timezone.utc) + timedelta(days=14)).isoformat()}


def confirmed_web_draft(app, client, token):
    draft = add_draft(app, complete=True)
    confirm_all_patients(client, app, draft.id, token)
    return app.state.raw_audits.get(draft.id, 1, True)


def test_first_readiness_survives_completion_before_finalization_and_ties(database):
    doctors = [r['id'] for r in database.all('SELECT id FROM doctors ORDER BY id LIMIT 4')]
    payload = tracked_payload({doctors[0]: ['yes'] * 5, doctors[1]: ['yes'] * 3 + ['no'] * 2,
                               doctors[2]: ['yes'] * 5, doctors[3]: ['na'] * 5})
    for sample in payload['samples']:
        first_checks.confirm_first_check(payload, sample['id'], 1)
    for sample in payload['samples']:
        if sample['answers']['custom'] == 'no':
            update_sample(payload, sample['id'], {'custom': 'yes'}, user_id=1)
    repo = PerformanceRepository(database)
    repo.finalize('tracked', 1, payload)
    dashboard = repo.dashboard('all')
    board = {r['doctor_id']: r for r in dashboard['readiness_leaderboard']}
    assert board[doctors[0]]['readiness'] == board[doctors[0]]['current'] == 100
    assert board[doctors[1]]['readiness'] == 60 and board[doctors[1]]['current'] == 100
    assert board[doctors[1]]['recovered'] == board[doctors[1]]['followup_unknown'] == 2
    assert board[doctors[0]]['rank'] == board[doctors[2]]['rank'] == 1
    assert board[doctors[1]]['rank'] == 2
    assert board[doctors[3]]['rank'] is None and board[doctors[3]]['readiness'] is None
    assert dashboard['histogram'][-1]['count'] == 2
    assert dashboard['readiness_summary']['first_applicable'] == 15
    assert dashboard['readiness_criteria'][0]['readiness'] == 86.7
    assert [r['rank'] for r in dashboard['leaderboard']] == [1, 1, 2, None]


def test_reminders_deduplicate_items_and_count_bulk_events(database):
    doctor = database.one('SELECT id FROM doctors LIMIT 1')['id']
    payload = tracked_payload({doctor: ['no', 'no']})
    for sample in payload['samples']:
        first_checks.confirm_first_check(payload, sample['id'], 1)
    targets = [{'sample_id': s['id'], 'criterion_id': 'custom'} for s in payload['samples']]
    reminder = first_checks.log_reminder(payload, targets, utcnow(), 1)
    first_checks.log_reminder(payload, targets, utcnow(), 1)
    first = payload['samples'][0]
    update_sample(payload, first['id'], {'custom': 'yes'}, user_id=1)
    assert first['followups']['custom']['outcome'] == 'unknown'
    with pytest.raises(RawAuditError, match='Explicit verification'):
        update_sample(payload, first['id'], {'custom': 'yes'}, {'custom': {'outcome': 'after_reminder', 'reminder_id': reminder['id']}}, 1)
    with pytest.raises(RawAuditError, match='reminder is recorded'):
        update_sample(payload, first['id'], {'custom': 'yes'}, {'custom': {'outcome': 'no_reminder_recorded'}}, 1)
    update_sample(payload, first['id'], {'custom': 'yes'},
                  {'custom': {'outcome': 'after_reminder', 'reminder_id': reminder['id'], 'verified': True}}, 1)
    repo = PerformanceRepository(database)
    repo.finalize('reminders', 1, payload)
    totals = repo.dashboard('all')['readiness_summary']
    assert totals['reminded_items'] == 2 and totals['reminder_events'] == 2
    assert totals['recovered'] == totals['after_reminder'] == 1
    assert repo.readiness_score('reminders')['reminder_events'] == 2
    assert database.one("SELECT reminder_events FROM performance_metrics WHERE audit_id='reminders'")['reminder_events'] == 2
    assert repo.dashboard('all', doctor, 'custom')['readiness_summary']['reminder_events'] == 2


def test_confirmation_gate_idempotency_revision_and_legacy(session):
    app, client, token = session
    draft = add_draft(app, complete=True)
    base = f'/raw-audits/{draft.id}'
    headers = {'X-CSRF-Token': token}
    assert client.post(base + '/finalize', data={'csrf_token': token}).status_code == 422
    first_id = draft.payload['samples'][0]['id']
    endpoint = f'{base}/samples/{first_id}/first-check'
    body = {'version': draft.revision, 'request_id': 'confirm-one'}
    assert client.put(endpoint, json=body).status_code == 403
    result = client.put(endpoint, headers=headers, json=body)
    assert result.status_code == 200
    assert result.json()['first_checks']['confirmed'] == 1
    replay = client.put(endpoint, headers=headers, json=body)
    assert replay.status_code == 200 and replay.json()['version'] == result.json()['version']
    other = f"{base}/samples/{draft.payload['samples'][1]['id']}/first-check"
    assert client.put(other, headers=headers, json=body).status_code == 422
    assert client.put(other, headers=headers, json={**body, 'request_id': 'other-first'}).status_code == 409
    assert app.state.raw_audits.get(draft.id, 1, True).payload['samples'][1].get('first_check') is None
    legacy = add_draft(app, complete=True)
    legacy.payload.pop('first_check_version')
    legacy = app.state.raw_audits.save(legacy)
    assert client.put(f"/raw-audits/{legacy.id}/samples/{legacy.payload['samples'][0]['id']}/first-check",
                      headers=headers, json={'version': legacy.revision, 'request_id': 'legacy-one'}).status_code == 422
    assert client.post(f'/raw-audits/{legacy.id}/finalize', data={'csrf_token': token}, follow_redirects=False).status_code == 303


def test_confirmed_snapshot_survives_bulk_undo_and_replacement(session):
    app, client, token = session
    draft = confirmed_web_draft(app, client, token)
    first = next(s for s in draft.payload['samples'] if draft.payload['reserves'][s['group_key']])
    original = copy.deepcopy(first['first_check'])
    bulk_update_samples(draft.payload, [{'sample_id': first['id'], 'criterion_id': 'plan', 'value': 'yes'}], 1)
    assert first['first_check'] == original
    bulk_update_samples(draft.payload, [{'sample_id': first['id'], 'criterion_id': 'plan', 'value': 'no'}], 1)
    assert first['first_check'] == original
    with pytest.raises(RawAuditError):
        update_sample(draft.payload, first['id'], {'plan': None}, user_id=1)
    old_id = first['id']
    replacement = replace_sample(draft.payload, old_id, 'Chart unavailable')
    assert replacement['id'] != old_id and 'first_check' not in replacement
    assert replacement['replacements'][-1]['first_check'] == original
    assert first_checks.summary(draft.payload)['confirmed'] == len(draft.payload['samples']) - 1


def test_reminder_api_replay_amendment_authorization_and_export(session, app_settings):
    app, client, token = session
    draft = confirmed_web_draft(app, client, token)
    base = f'/raw-audits/{draft.id}'
    sample_id = draft.payload['samples'][0]['id']
    headers = {'X-CSRF-Token': token}
    body = {'version': draft.revision, 'request_id': 'reminder-first', 'sent_at': utcnow(),
            'targets': [{'sample_id': sample_id, 'criterion_id': 'plan'}]}
    sent = client.post(base + '/reminders', headers=headers, json=body)
    assert sent.status_code == 200, sent.text
    replay = client.post(base + '/reminders', headers=headers, json=body)
    assert replay.json()['version'] == sent.json()['version']
    assert len(replay.json()['first_checks']['reminders']) == 1
    reminder_id = replay.json()['first_checks']['reminders'][0]['id']
    updated = client.put(f'{base}/samples/{sample_id}', headers=headers,
                         json={'version': replay.json()['version'], 'answers': {'plan': 'yes'},
                               'followups': {'plan': {'outcome': 'after_reminder', 'reminder_id': reminder_id, 'verified': True}}})
    assert updated.status_code == 200
    finalized = client.post(base + '/finalize', data={'csrf_token': token}, follow_redirects=False)
    url = finalized.headers['location']
    review_all_messages(client, app, url, token)
    assert client.post(url + '/export', data={'csrf_token': token}).status_code == 200
    retained = app.state.raw_audits.get(draft.id, 1, True)
    assert len(retained.payload['reminders']) == 1
    assert retained.export_state == 'exported'
    amend = f'{base}/samples/{sample_id}/first-check/amend'
    values = {'version': retained.revision, 'answers': {'plan': 'yes'}, 'reason': 'Original entry was mistaken'}
    app.state.db.execute("UPDATE users SET role='operator' WHERE id=1")
    assert client.put(amend, headers=headers, json=values).status_code == 403
    app.state.db.execute("UPDATE users SET role='admin' WHERE id=1")
    assert client.put(amend, headers=headers, json={**values, 'reason': ' '}).status_code == 422
    result = client.put(amend, headers=headers, json=values)
    assert result.status_code == 200
    amended = result.json()['first_checks']['samples'][sample_id]['first_check']
    assert amended['original_answers']['plan'] == 'no' and amended['answers']['plan'] == 'yes'
    assert amended['amendments'][0]['reason'] == values['reason']
    assert result.json()['readiness']['after_reminder'] == 0
    assert result.json()['export_state'] == 'exported'  # Only grading evidence changed.
    restarted = create_app(app_settings)
    assert restarted.state.raw_audits.get(draft.id, 1, True).payload['samples'][0]['first_check'] == amended
    assert restarted.state.performance.readiness_score(draft.id) == result.json()['readiness']
    app.state.db.execute('UPDATE audit_drafts SET expires_at=? WHERE id=?',
                         ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), draft.id))
    assert client.put(amend, headers=headers, json=values).status_code == 404
    assert app.state.performance.readiness_score(draft.id)['first_yes'] > 0


def test_evidence_validation_and_atomic_bulk_changes():
    payload = tracked_payload({1: ['no', 'no']})
    for sample in payload['samples']:
        first_checks.confirm_first_check(payload, sample['id'], 1)
    before = copy.deepcopy(payload)
    with pytest.raises(RawAuditError, match='Explicit verification'):
        bulk_update_samples(payload, [
            {'sample_id': '1-0', 'criterion_id': 'custom', 'value': 'yes'},
            {'sample_id': '1-1', 'criterion_id': 'custom', 'value': 'yes', 'followup': {'outcome': 'after_reminder', 'verified': True}},
        ], 1)
    assert payload == before
    for when in ['invalid', '2026-01-01T00:00:00', (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                 (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()]:
        with pytest.raises(RawAuditError):
            first_checks.log_reminder(payload, [{'sample_id': '1-0', 'criterion_id': 'custom'}], when, 1)
    update_sample(payload, '1-0', {'custom': 'yes'}, {'custom': {'outcome': 'no_reminder_recorded'}}, 1)
    assert payload['samples'][0]['followups']['custom']['outcome'] == 'no_reminder_recorded'
    # A later-recorded reminder changes unsupported "no reminder" evidence to unknown, never to verified.
    first_checks.log_reminder(payload, [{'sample_id': '1-0', 'criterion_id': 'custom'}],
                              payload['samples'][0]['first_check']['confirmed_at'], 1)
    assert payload['samples'][0]['followups']['custom']['outcome'] == 'unknown'


def test_additive_migration_is_repeatable_and_legacy_is_unranked(tmp_path):
    db = Database(tmp_path / 'old.db')
    with sqlite3.connect(db.path) as connection:
        connection.executescript(SCHEMA)
    db.initialize('Temporary123!')
    db.initialize('Temporary123!')
    columns = {r['name'] for r in db.all('PRAGMA table_info(performance_metrics)')}
    assert set(first_checks.METRIC_FIELDS) <= columns
    doctor = db.one('SELECT id FROM doctors LIMIT 1')['id']
    legacy = tracked_payload({doctor: ['yes']})
    legacy.pop('first_check_version')
    PerformanceRepository(db).finalize('legacy', 1, legacy)
    data = PerformanceRepository(db).dashboard('all')
    assert data['legacy_leaderboard'][0]['current'] == 100
    assert not data['readiness_leaderboard']
    assert data['readiness_summary']['readiness'] is None


def test_bilingual_forms_and_empty_dashboard_filters(session):
    app, client, token = session
    draft = add_draft(app)
    for lang in ['en', 'ar']:
        page = client.get(f'/raw-audits/{draft.id}?lang={lang}')
        assert page.status_code == 200
        assert 'id="confirm-first-check"' in page.text and 'id="reminder-form"' in page.text
        assert 'id="amend-first-check"' in page.text
        performance = client.get(f'/admin/performance?doctor_id=&criterion_id=&lang={lang}')
        assert performance.status_code == 200
        assert ('Ready at first check' if lang == 'en' else 'جاهز في الفحص الأول') in performance.text
        assert ('Not graded' if lang == 'en' else 'غير مُقيّم') in performance.text


def test_aggregate_failure_rolls_back_amendment_and_encrypted_evidence(session, monkeypatch):
    app, client, token = session
    draft = confirmed_web_draft(app, client, token)
    base = f'/raw-audits/{draft.id}'
    assert client.post(base + '/finalize', data={'csrf_token': token}, follow_redirects=False).status_code == 303
    draft = app.state.raw_audits.get(draft.id, 1, True)
    before = copy.deepcopy(draft.payload)
    before_score = app.state.performance.readiness_score(draft.id)
    def fail(*args):
        raise RuntimeError('Simulated aggregate failure')
    monkeypatch.setattr(app.state.performance, 'sync_first_checks', fail)
    response = client.put(f"{base}/samples/{draft.payload['samples'][0]['id']}/first-check/amend",
                          headers={'X-CSRF-Token': token},
                          json={'version': draft.revision, 'answers': {'plan': 'yes'}, 'reason': 'Verified original entry error'})
    assert response.status_code == 500
    retained = app.state.raw_audits.get(draft.id, 1, True)
    assert retained.revision == draft.revision and retained.payload == before
    assert app.state.performance.readiness_score(draft.id) == before_score
