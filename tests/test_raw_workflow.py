from __future__ import annotations

import io
import re
from datetime import datetime

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from app.audit_workbook import generate_detailed_workbook
from app.main import create_app
from app.raw_audits import RawAuditRepository, create_payload, replace_sample
from app.raw_parsing import parse_raw_workbook
from tests.test_web import review_all_messages, confirm_all_patients


from tests.synthetic import RAW_FIXTURE, PREPARED_FIXTURE



def csrf_from(response) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match
    return match.group(1)


def authenticate(client: TestClient) -> None:
    login = client.get("/login")
    response = client.post(
        "/login",
        data={"csrf_token": csrf_from(login), "username": "admin", "password": "Temporary123!"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/change-password"
    page = client.get("/change-password")
    response = client.post(
        "/change-password",
        data={"csrf_token": csrf_from(page), "password": "NewPassword123!", "confirm": "NewPassword123!"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/"


def test_synthetic_raw_xls_is_parsed_from_content_and_sampled() -> None:
    parsed = parse_raw_workbook(RAW_FIXTURE.read_bytes(), RAW_FIXTURE.name)
    assert parsed.sheet == "Sheet"
    assert parsed.source_row_count == 152
    assert len(parsed.candidates) == 144
    assert parsed.start_date.isoformat() == "2026-09-05"
    assert parsed.end_date.isoformat() == "2026-09-10"
    assert len({candidate.doctor for candidate in parsed.candidates}) == 24
    assert any(candidate.visit_date.isoformat() == "2026-09-10" for candidate in parsed.candidates)
    assert any(candidate.treated == "لا" for candidate in parsed.candidates)
    assert parsed.issues == []
    assert "8 duplicate" in parsed.warnings[0]

    payload = create_payload(parsed, RAW_FIXTURE.name, "doctor_day", 2)
    assert len(payload["reserves"]) == 48
    assert len(payload["samples"]) == 96
    assert len({sample["candidate"]["doctor"] for sample in payload["samples"]}) == 24


def test_raw_xlsx_uses_the_same_semantic_headers() -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["عولج\n Treated", "العيادة\nClinic", "الخروج\nExit", "الدخول\nEntry", "النداء\nCalling", "الاستقبال\nRecepion", "الملف\nFile", "المريض\nPatient"])
    sheet.append(["د. طبيب تجريبي", "", "", "", "", "", "Doctor name - إسم الطبيب", ""])
    sheet.append(["نعم", "Example Clinic", datetime(2026, 9, 5, 11, 30), datetime(2026, 9, 5, 11), datetime(2026, 9, 5, 10, 55), datetime(2026, 9, 5, 10, 50), 1001, "مريض أول"])
    sheet.append(["لا", "Example Clinic", "", datetime(2026, 9, 6, 13), datetime(2026, 9, 6, 12, 45), datetime(2026, 9, 6, 12, 30), 1002, "مريض ثان"])
    output = io.BytesIO()
    workbook.save(output)

    parsed = parse_raw_workbook(output.getvalue(), "raw-report.xlsx")
    assert len(parsed.candidates) == 2
    assert parsed.start_date.isoformat() == "2026-09-05"
    assert parsed.end_date.isoformat() == "2026-09-06"
    assert parsed.candidates[1].treated == "لا"


def test_encrypted_draft_is_stable_and_supports_replacement(database) -> None:
    parsed = parse_raw_workbook(RAW_FIXTURE.read_bytes(), RAW_FIXTURE.name)
    payload = create_payload(parsed, RAW_FIXTURE.name, "doctor_period", 1)
    repository = RawAuditRepository(database, b"x" * 32, 604800)
    draft = repository.create(1, payload)
    plaintext = database.one("SELECT encrypted_payload FROM audit_drafts WHERE id=?", (draft.id,))["encrypted_payload"]
    first_patient = payload["samples"][0]["candidate"]["patient"].encode("utf-8")
    assert first_patient not in plaintext
    assert RAW_FIXTURE.name.encode("utf-8") not in plaintext

    sample = next(item for item in draft.payload["samples"] if draft.payload["reserves"][item["group_key"]])
    previous_file = sample["candidate"]["file_number"]
    replacement = replace_sample(draft.payload, sample["id"], "Chart unavailable")
    assert replacement["candidate"]["file_number"] != previous_file
    assert replacement["replacements"][0]["reason"] == "Chart unavailable"
    repository.save(draft)
    reloaded = repository.get(draft.id, 1, False)
    assert reloaded.payload == draft.payload


def test_generated_detailed_workbook_has_audit_and_summary_tables() -> None:
    parsed = parse_raw_workbook(RAW_FIXTURE.read_bytes(), RAW_FIXTURE.name)
    payload = create_payload(parsed, RAW_FIXTURE.name, "doctor_period", 1)
    for sample in payload["samples"]:
        sample.update(progress="yes", consent="na", plan="no")
    content, filename = generate_detailed_workbook(payload)
    workbook = load_workbook(io.BytesIO(content), data_only=False)
    sheet = workbook.active
    assert filename == "متابعة الاطباء تفصيلية 05-10 Sep.xlsx"
    assert [sheet.cell(1, column).value for column in range(1, 11)] == [
        "التاريخ", "الطبيب", "اسم المريض", "رقم الملف", "كتابة الملاحظات",
        "توقيع الاقرار", "توقيع الخطة العلاجية", "النداء", "الدخول", "الخروج",
    ]
    assert sheet.sheet_view.rightToLeft is True
    assert sheet["M1"].value == "نسبة التزام الأطباء خلال الفترة — عينات عشوائية"
    assert sheet["V3"].value == "مواعيد عشوائية منطبقة (الخطة)"
    assert sheet["N4"].value.startswith("=COUNTIFS")
    assert workbook.calculation.fullCalcOnLoad is True
    cached = load_workbook(io.BytesIO(content), data_only=True).active
    assert cached["N4"].value == 1
    assert cached["O4"].value == 1
    assert cached["P4"].value == 1
    assert cached["Q4"].value == 0
    assert cached["R4"].value == "-"
    assert cached["S4"].value == 0
    assert cached["T4"].value == 0
    assert cached["U4"].value == 0
    assert cached["V4"].value == 1


def test_raw_web_flow_finalizes_downloads_and_keeps_correction_copy(app_settings) -> None:
    app = create_app(app_settings)
    with TestClient(app) as client:
        authenticate(client)
        page = client.get("/")
        with RAW_FIXTURE.open("rb") as workbook:
            response = client.post(
                "/raw-audits",
                data={"csrf_token": csrf_from(page), "sampling_unit": "doctor_period", "sample_size": "1"},
                files={"raw_file": (RAW_FIXTURE.name, workbook, "application/vnd.ms-excel")},
                follow_redirects=False,
            )
        assert response.status_code == 303
        assert response.headers["location"].startswith("/raw-audits/")
        draft_id = response.headers["location"].rsplit("/", 1)[-1]
        review = client.get(response.headers["location"])
        assert review.status_code == 200
        assert "152" in review.text
        assert "24" in review.text

        draft = app.state.raw_audits.get(draft_id, 1, True)
        first = draft.payload["samples"][0]
        saved = client.put(
            f"/raw-audits/{draft_id}/samples/{first['id']}",
            headers={"X-CSRF-Token": csrf_from(review)},
            json={"progress": "yes", "consent": "na", "plan": "no", "version": draft.revision},
        )
        assert saved.status_code == 200
        draft = app.state.raw_audits.get(draft_id, 1, True)
        for sample in draft.payload["samples"]:
            sample.update(progress="yes", consent="na", plan="no")
        app.state.raw_audits.save(draft)
        confirm_all_patients(client, app, draft_id, csrf_from(review))

        ready = client.get(f"/raw-audits/{draft_id}")
        finalized = client.post(
            f"/raw-audits/{draft_id}/finalize",
            data={"csrf_token": csrf_from(ready)},
            follow_redirects=False,
        )
        assert finalized.status_code == 303
        assert finalized.headers["location"].startswith("/runs/")
        messages = client.get(finalized.headers["location"])
        assert "Detailed audit" in messages.text
        detailed = client.get(f"/raw-audits/{draft_id}/workbook")
        assert detailed.status_code == 200
        assert len(detailed.content) > 8_000
        review_all_messages(client, app, finalized.headers["location"], csrf_from(messages))
        exported = client.post(
            finalized.headers["location"] + "/export",
            data={"csrf_token": csrf_from(messages)},
        )
        assert exported.status_code == 200
        retained = app.state.raw_audits.get(draft_id, 1, True)
        assert retained is not None
        assert retained.status == "finalized"
        assert retained.can_edit is True
        assert app.state.performance.audit_score(draft_id)["current"] == 50.0
        correction_page = client.get(f"/raw-audits/{draft_id}")
        assert "Copy answers" in correction_page.text
        corrected = client.put(
            f"/raw-audits/{draft_id}/samples/{retained.payload['samples'][0]['id']}",
            headers={"X-CSRF-Token": csrf_from(correction_page)},
            json={"answers": {"plan": "yes"}, "version": retained.revision},
        )
        assert corrected.status_code == 200
        assert corrected.json()["performance"] == {
            "baseline": 50.0, "current": 52.1, "delta": 2.1, "applicable": 48,
        }
        assert app.state.db.one(
            "SELECT COUNT(*) total FROM audit_corrections WHERE audit_id=?", (draft_id,),
        )["total"] == 1
        performance = client.get("/admin/performance?range=all")
        assert performance.status_code == 200
        assert "Doctor leaderboard" in performance.text
        assert "52.1%" in performance.text
