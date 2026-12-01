from app.database import utcnow
from app.performance import PerformanceRepository
from app.raw_audits import RawAuditRepository
from app.reset_audit_data import AUDIT_TABLES, CONFIG_TABLES, clear_audit_data
from tests.test_performance import performance_payload


def test_reset_removes_history_and_preserves_configuration(database):
    doctor = database.one('SELECT id FROM doctors LIMIT 1')['id']
    payload = performance_payload(doctor)
    payload['status'] = 'finalized'
    drafts = RawAuditRepository(database, b'p' * 32, 1209600)
    draft = drafts.create(1, payload)
    performance = PerformanceRepository(database)
    performance.finalize(draft.id, 1, payload)
    payload['samples'][0]['answers']['plan'] = 'yes'
    performance.record_corrections(draft.id, payload, [{'sample_id': 'sample-a', 'doctor_id': doctor,
        'criterion_id': 'plan', 'previous': 'no', 'value': 'yes'}], 1)
    database.execute('INSERT INTO performance_reminders VALUES(?,?,?,?)', (draft.id, 'reminder', doctor, 'plan'))
    database.log_event(1, 'export', 1)
    before = {table: [tuple(r) for r in database.all(f'SELECT * FROM {table} ORDER BY rowid')] for table in CONFIG_TABLES}
    result = clear_audit_data(database.path)
    assert result['removed']['audit_drafts'] == 1
    assert result['removed']['audit_corrections'] == 1
    assert result['removed']['performance_reminders'] == 1
    assert all(result['remaining'][name] == 0 for name in AUDIT_TABLES)
    after = {table: [tuple(r) for r in database.all(f'SELECT * FROM {table} ORDER BY rowid')] for table in CONFIG_TABLES}
    assert after == before
    assert all(value == 0 for value in clear_audit_data(database.path)['removed'].values())
