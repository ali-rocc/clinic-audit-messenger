from __future__ import annotations

import io

import pytest
import re
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.audit_workbook import generate_detailed_workbook
from app.main import create_app
from app.criteria import AuditCriteria, CriterionError
from app.parsing import parse_workbook
from app.raw_audits import RawAuditRepository, create_payload, payload_to_parsed_audit
from app.raw_parsing import parse_raw_workbook


from tests.synthetic import RAW_FIXTURE, PREPARED_FIXTURE


def csrf_from(response) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match
    return match.group(1)


def authenticate(client: TestClient) -> None:
    page = client.get("/login")
    client.post("/login", data={"csrf_token": csrf_from(page), "username": "admin", "password": "Temporary123!"})
    page = client.get("/change-password")
    client.post("/change-password", data={"csrf_token": csrf_from(page), "password": "NewPassword123!", "confirm": "NewPassword123!"})


def add_custom_criterion(database) -> tuple[AuditCriteria, str]:
    manager = AuditCriteria(database)
    criterion_id = manager.create(
        label_en="Allergy Documentation", label_ar="توثيق الحساسية",
        aliases=["Allergy status", "حالة الحساسية"],
        message_complete="✅ *Allergy Documentation:* Completed in all sampled files.",
        message_missing="❌ *Allergy Documentation:* Missing in the following files:",
        message_na="➖ *Allergy Documentation:* Not applicable this week.", active=True,
    )
    return manager, criterion_id


def test_admin_criteria_are_unique_ordered_and_preserve_used_items(database) -> None:
    manager, criterion_id = add_custom_criterion(database)
    assert [item["id"] for item in manager.list()][-1] == criterion_id
    with pytest.raises(CriterionError):
        manager.create(
            "Duplicate", "مكرر", ["Allergy status"], "yes", "no", "na", True,
        )
    manager.move(criterion_id, "up")
    assert [item["id"] for item in manager.list()][-2] == criterion_id
    manager.mark_used([criterion_id])
    with pytest.raises(CriterionError):
        manager.delete(criterion_id)
    item = manager.get(criterion_id)
    manager.update(
        criterion_id, item["label_en"], item["label_ar"], item["aliases"],
        item["message_complete"], item["message_missing"], item["message_na"], False,
    )
    assert manager.get(criterion_id)["active"] is False


def test_raw_audit_snapshots_custom_criteria_and_generates_dynamic_workbook(database) -> None:
    manager, criterion_id = add_custom_criterion(database)
    criteria = manager.snapshot()
    raw = parse_raw_workbook(RAW_FIXTURE.read_bytes(), "synthetic-raw.xls")
    payload = create_payload(raw, "synthetic-raw.xls", "doctor_period", 1, criteria)
    payload["samples"] = payload["samples"][:2]
    for sample in payload["samples"]:
        sample["answers"] = {item["id"]: "yes" for item in criteria}
        sample.update(progress="yes", consent="yes", plan="yes")

    item = manager.get(criterion_id)
    manager.update(
        criterion_id, "Renamed Later", item["label_ar"], item["aliases"],
        item["message_complete"], item["message_missing"], item["message_na"], True,
    )
    assert next(item for item in payload["criteria"] if item["id"] == criterion_id)["label_en"] == "Allergy Documentation"

    content, _ = generate_detailed_workbook(payload)
    workbook = load_workbook(io.BytesIO(content), data_only=False)
    sheet = workbook.active
    assert [sheet.cell(1, column).value for column in range(1, 12)] == [
        "التاريخ", "الطبيب", "اسم المريض", "رقم الملف", "كتابة الملاحظات",
        "توقيع الاقرار", "توقيع الخطة العلاجية", "توثيق الحساسية", "النداء", "الدخول", "الخروج",
    ]
    assert workbook["_audit_metadata"].sheet_state == "hidden"
    assert sheet["N3"].value == "الطبيب"
    assert sheet["P3"].value.endswith("منطبق")
    cached = load_workbook(io.BytesIO(content), data_only=True).active
    assert cached["O4"].value == 1
    assert cached["R4"].value == 1
    assert cached["AA4"].value == 1

    parsed = parse_workbook(content, criteria=criteria)
    assert [item["id"] for item in parsed.criteria] == ["progress", "consent", "plan", criterion_id]
    assert all(row.value(criterion_id) is True for row in parsed.rows)


def test_version_one_draft_is_upgraded_to_answer_map(database) -> None:
    raw = parse_raw_workbook(RAW_FIXTURE.read_bytes(), "synthetic-raw.xls")
    payload = create_payload(raw, "synthetic-raw.xls", "doctor_period", 1)
    payload["version"] = 1
    payload.pop("criteria")
    payload.pop("draft_version")
    for sample in payload["samples"]:
        sample.pop("answers")
        sample.update(progress="yes", consent="na", plan="no")
    repository = RawAuditRepository(database, b"z" * 32, 604800)
    draft = repository.create(1, payload)
    assert draft.payload["version"] == 2
    assert draft.payload["samples"][0]["answers"] == {"progress": "yes", "consent": "na", "plan": "no"}
    assert len(payload_to_parsed_audit(draft.payload).criteria) == 3


def test_admin_page_creates_criteria_and_grid_api_rejects_stale_writes(app_settings) -> None:
    app = create_app(app_settings)
    with TestClient(app) as client:
        authenticate(client)
        admin_page = client.get("/admin/audit-criteria")
        assert admin_page.status_code == 200
        assert "Audit checklist" in admin_page.text
        created = client.post(
            "/admin/audit-criteria",
            data={
                "csrf_token": csrf_from(admin_page), "label_en": "Radiograph Review",
                "label_ar": "مراجعة الأشعة", "aliases": "Radiograph\nالأشعة",
                "message_complete": "✅ Radiograph complete", "message_missing": "❌ Radiograph missing",
                "message_na": "➖ Radiograph N/A", "active": "on",
            }, follow_redirects=False,
        )
        assert created.status_code == 303
        custom_id = app.state.criteria.list()[-1]["id"]

        home = client.get("/")
        with RAW_FIXTURE.open("rb") as workbook:
            response = client.post(
                "/raw-audits", data={"csrf_token": csrf_from(home), "sampling_unit": "doctor_period", "sample_size": "1"},
                files={"raw_file": ("synthetic-raw.xls", workbook, "application/vnd.ms-excel")}, follow_redirects=False,
            )
        draft_id = response.headers["location"].rsplit("/", 1)[-1]
        review = client.get(response.headers["location"])
        assert 'class="audit-sheet-table"' in review.text
        assert "Radiograph Review" in review.text
        draft = app.state.raw_audits.get(draft_id, 1, True)
        sample_id = draft.payload["samples"][0]["id"]
        first = client.put(
            f"/raw-audits/{draft_id}/samples/{sample_id}", headers={"X-CSRF-Token": csrf_from(review)},
            json={"answers": {custom_id: "yes"}, "version": draft.revision},
        )
        assert first.status_code == 200
        stale = client.put(
            f"/raw-audits/{draft_id}/samples/{sample_id}", headers={"X-CSRF-Token": csrf_from(review)},
            json={"answers": {custom_id: "no"}, "version": draft.revision},
        )
        assert stale.status_code == 409
