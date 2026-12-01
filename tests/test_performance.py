from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.performance import PerformanceRepository, compliance
from app.raw_audits import RawAuditError, RawAuditRepository, bulk_update_samples, payload_can_edit, update_sample
from app.database import utcnow
from tests.test_web import csrf_from, login_and_change_password


def performance_payload(doctor_id: int) -> dict:
    criteria = [
        {"id": "progress", "label_en": "Progress note", "label_ar": "ملاحظات التقدم", "position": 1},
        {"id": "plan", "label_en": "Treatment plan", "label_ar": "الخطة العلاجية", "position": 2},
    ]
    return {
        "period_start": "2026-09-01", "period_end": "2026-09-07",
        "finalized_at": "2026-09-08T08:00:00+00:00",
        "correction_deadline": "2026-09-22T08:00:00+00:00",
        "criteria": criteria,
        "samples": [
            {"id": "sample-a", "doctor_id": doctor_id, "answers": {"progress": "yes", "plan": "no"}},
            {"id": "sample-b", "doctor_id": doctor_id, "answers": {"progress": "na", "plan": "yes"}},
        ],
    }


def test_compliance_excludes_na_and_handles_empty_denominator() -> None:
    assert compliance(3, 1) == 75.0
    assert compliance(0, 0) is None


def test_performance_preserves_baseline_and_tracks_current(database) -> None:
    doctor_id = database.one("SELECT id FROM doctors ORDER BY id LIMIT 1")["id"]
    payload = performance_payload(doctor_id)
    repository = PerformanceRepository(database)
    repository.finalize("audit-1", 1, payload)

    assert repository.audit_score("audit-1") == {
        "baseline": 66.7, "current": 66.7, "delta": 0.0, "applicable": 3,
    }
    payload["samples"][0]["answers"]["plan"] = "yes"
    repository.record_corrections("audit-1", payload, [{
        "sample_id": "sample-a", "doctor_id": doctor_id, "criterion_id": "plan",
        "previous": "no", "value": "yes",
    }], 1)

    score = repository.audit_score("audit-1")
    assert score == {"baseline": 66.7, "current": 100.0, "delta": 33.3, "applicable": 3}
    dashboard = repository.dashboard("all")
    assert dashboard["leaderboard"][0]["baseline"] == 66.7
    assert dashboard["leaderboard"][0]["current"] == 100.0
    assert dashboard["histogram"][-1]["count"] == 0
    assert dashboard["legacy_leaderboard"][0]["rank"] is None
    event = database.one("SELECT * FROM audit_corrections WHERE audit_id='audit-1'")
    assert event["sample_id"] == "sample-a"
    assert event["previous_value"] == "no"
    assert event["new_value"] == "yes"


def test_bulk_updates_have_no_cell_cap_and_validate_before_mutating() -> None:
    criterion = {"id": "progress", "label_en": "Progress", "label_ar": "Progress", "position": 1}
    samples = [{"id": f"sample-{index}", "answers": {"progress": None}} for index in range(5001)]
    payload = {"status": "in_progress", "criteria": [criterion], "samples": samples}
    updates = [{"sample_id": sample["id"], "criterion_id": "progress", "value": "yes"} for sample in samples]
    bulk_update_samples(payload, updates)
    assert all(sample["answers"]["progress"] == "yes" for sample in samples)

    payload["samples"][0]["answers"]["progress"] = "no"
    with pytest.raises(RawAuditError, match="same checklist cell"):
        bulk_update_samples(payload, [updates[0], updates[0]])
    assert payload["samples"][0]["answers"]["progress"] == "no"


def test_correction_window_boundary_is_exclusive() -> None:
    boundary = datetime(2026, 9, 22, 8, tzinfo=timezone.utc)
    payload = {"status": "finalized", "correction_deadline": boundary.isoformat()}
    assert payload_can_edit(payload, boundary - timedelta(microseconds=1)) is True
    assert payload_can_edit(payload, boundary) is False


def test_finalized_answer_cannot_be_cleared() -> None:
    payload = {
        "status": "finalized",
        "correction_deadline": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        "criteria": [{"id": "progress"}],
        "samples": [{"id": "sample-a", "answers": {"progress": "yes"}}],
    }
    with pytest.raises(RawAuditError, match="cannot be cleared"):
        update_sample(payload, "sample-a", {"progress": None})
    assert payload["samples"][0]["answers"]["progress"] == "yes"


def test_performance_page_is_admin_only(app_settings) -> None:
    app = create_app(app_settings)
    with TestClient(app) as client:
        login_and_change_password(client)
        page = client.get("/admin/performance")
        assert page.status_code == 200
        assert "Doctor performance" in page.text
        assert "Doctor leaderboard" in page.text

        app.state.db.execute("UPDATE users SET role='operator',updated_at=? WHERE id=1", (utcnow(),))
        denied = client.get("/admin/performance")
        assert denied.status_code == 403


def test_expired_patient_draft_does_not_remove_performance(database) -> None:
    doctor_id = database.one("SELECT id FROM doctors ORDER BY id LIMIT 1")["id"]
    payload = performance_payload(doctor_id)
    payload["status"] = "finalized"
    drafts = RawAuditRepository(database, b"p" * 32, 14 * 24 * 60 * 60)
    draft = drafts.create(1, payload)
    repository = PerformanceRepository(database)
    repository.finalize(draft.id, 1, payload)
    database.execute(
        "UPDATE audit_drafts SET expires_at=? WHERE id=?",
        ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), draft.id),
    )
    drafts.cleanup()
    assert drafts.get(draft.id, 1, True) is None
    assert repository.audit_score(draft.id)["current"] == 66.7
    assert repository.closed_history(1, False)[0]["audit_id"] == draft.id
