from __future__ import annotations

import io
import time
from datetime import date
from decimal import Decimal
from unittest.mock import patch
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from app.agreements import (AgreementGroup, AgreementRow, CLINIC_NAME, HEADERS, default_report_date, discover_agreement_sheets,
                            generate_agreement_messages, parse_agreements)
from app.agreement_export import DISCUSSION_HEADERS, export_all_doctor_agreements
from app.main import create_app
from app.parsing import WorkbookError
from app.runs import PendingAgreementRun
from tests.test_web import csrf_from, login_and_change_password


LEGACY_HEADERS = ("File No.", "Patient Name", "Doctor", "Net", "Invoiced", "Remained")


def workbook_bytes(rows, headers=LEGACY_HEADERS, multiple=False):
    workbook = Workbook()
    workbook.active.title = "Balances"
    workbook.active.append(list(headers))
    for row in rows:
        workbook.active.append(list(row))
    if multiple:
        workbook.copy_worksheet(workbook.active).title = "Second"
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def upload(client, token, content, filename="agreements_20260928.xlsx", report_date=""):
    return client.post("/agreements", content=content, headers={
        "Content-Type": "application/octet-stream", "X-CSRF-Token": token,
        "X-Workbook-Name": filename, "X-Report-Date": report_date,
    })


def test_parser_retains_repeats_and_identifiers():
    content = workbook_bytes([
        ("00012", "Patient A", "Doctor A", 1000, 200, 800),
        ("00012", "Patient A", "Doctor A", 2000, 0, 2000),
        ("3", "Patient B", "Doctor B", 100, 100, 0),
        ("4", "Patient C", "Doctor C", 100, 110, -10),
        (None,) * 6,
    ])
    assert discover_agreement_sheets(content) == ["Balances"]
    parsed = parse_agreements(content, "Balances")
    assert len(parsed.rows) == 2
    assert parsed.excluded_count == 2
    assert [r.file_number for r in parsed.rows] == ["00012", "00012"]
    assert [r.remained for r in parsed.rows] == [800, 2000]
    assert "1 repeated" in parsed.warnings[0]
    reordered = workbook_bytes([(800, "00012", 200, "Doctor A", 1000, "Patient A")],
                               ("Remained", "File No.", "Invoiced", "Doctor", "Net", "Patient Name"))
    assert parse_agreements(reordered, "Balances").rows[0] == parsed.rows[0]


@pytest.mark.parametrize("column,value", [(0, None), (1, ""), (2, 123), (3, "=1+1"),
                                         (3, "not an amount"), (3, "NaN"), (3, "1,2")])
def test_row_validation(column, value):
    row = ["001", "Patient", "Doctor", 80]
    row[column] = value
    with pytest.raises(WorkbookError) as caught:
        parse_agreements(workbook_bytes([row], HEADERS), "Balances")
    assert caught.value.issues[0].row == 2
    assert caught.value.issues[0].column == HEADERS[column]


def test_four_required_columns_and_ignored_extras():
    minimal = workbook_bytes([("001", "Patient", "Doctor", 80)], HEADERS)
    assert discover_agreement_sheets(minimal) == ["Balances"]
    parsed = parse_agreements(minimal, "Balances")
    # Extras, including the former required amounts, are never validated.
    extra = workbook_bytes([
        ("=1+1", 80, "Doctor", "001", "not an amount", "Patient", "ignored", "duplicate extra"),
        ("extra-only footer", None, None, None, None, None, None, None),
    ], ("Net", "Remained", "Doctor", "File No.", "Invoiced", "Patient Name", "Notes", "Net"))
    assert discover_agreement_sheets(extra) == ["Balances"]
    assert parse_agreements(extra, "Balances").rows == parsed.rows
    normalized = workbook_bytes([("001", "Patient", "Doctor", "1,234.50")],
                                (" file no ", "Patient  Name", "DOCTOR", "remained"))
    assert parse_agreements(normalized, "Balances").rows[0].remained == Decimal("1234.50")


@pytest.mark.parametrize("missing", HEADERS)
def test_each_required_column_is_checked(missing):
    with pytest.raises(WorkbookError, match="four required agreement columns"):
        discover_agreement_sheets(workbook_bytes([], [header for header in HEADERS if header != missing]))
    with pytest.raises(WorkbookError, match="duplicate agreement headers"):
        discover_agreement_sheets(workbook_bytes([], (*HEADERS, missing)))


def test_sheet_validation_empty_and_dates():
    with pytest.raises(WorkbookError):
        discover_agreement_sheets(b"not a workbook")
    with pytest.raises(WorkbookError):
        discover_agreement_sheets(workbook_bytes([], HEADERS[:-1]))
    assert parse_agreements(workbook_bytes([]), "Balances").rows == []
    assert default_report_date("agreements_20260928.xlsx") == date(2026, 9, 28)
    assert default_report_date("agreements_20260230.xlsx") == default_report_date()
    assert default_report_date("other.xlsx") == default_report_date()


def test_matching_uses_current_directory_and_groups_aliases(database):
    doctor = database.one("SELECT * FROM doctors WHERE canonical_ar=?", ("د. طبيب تجريبي 20",))
    database.execute("UPDATE doctors SET phone=? WHERE id=?", ("+12025550199", doctor["id"]))
    database.execute("INSERT INTO doctor_aliases(doctor_id,alias,normalized_alias) VALUES(?,?,?)",
                     (doctor["id"], "Demo Alias 20", "Demo Alias 20"))
    rows = [("001", "Patient A", doctor["canonical_ar"], 100, 20, 80),
            ("001", "Patient A", "Demo Alias 20", 200, 0, 200),
            ("002", "Patient B", CLINIC_NAME, 500, 0, 500),
            ("003", "Patient C", "Unknown Doctor", 10, 0, 10)]
    messages = generate_agreement_messages(parse_agreements(workbook_bytes(rows), "Balances"), database, date(2026, 9, 28)).messages
    assert len(messages) == 3
    ready = next(m for m in messages if m.status == "ready")
    assert ready.doctor.phone == "+12025550199"
    assert ready.row_count == 2 and ready.message.count("File #001") == 2
    assert "80.00" in ready.message and "200.00" in ready.message
    assert "overdue" not in ready.message and "Invoiced" not in ready.message
    special = next(m for m in messages if m.status == "clinic_exception")
    assert special.doctor is None and special.recipient_key == "clinic"
    assert "Dear Example Clinic Team," in special.message
    database.execute("UPDATE doctors SET phone=NULL WHERE id=?", (doctor["id"],))
    regenerated = generate_agreement_messages(parse_agreements(workbook_bytes(rows), "Balances"), database, date(2026, 9, 28))
    assert any(m.status == "missing_phone" for m in regenerated.messages)


def test_full_workflow_memory_only_review_export_and_isolation(app_settings):
    app = create_app(app_settings)
    content = workbook_bytes([("0001", "Patient A", "د. طبيب تجريبي 20", 100, 20, 80),
                              ("0002", "Patient B", CLINIC_NAME, 500, 0, 500),
                              ("0003", "Patient C", "Unmatched", 100, 0, 100)])
    with TestClient(app) as client:
        login_and_change_password(client)
        app.state.db.execute("UPDATE doctors SET phone=? WHERE canonical_ar=?", ("+12025550199", "د. طبيب تجريبي 20"))
        page = client.get("/agreements")
        assert "Prepare agreement messages" in page.text
        assert 'href="/agreements"' in page.text
        token = csrf_from(page)
        before = [tuple(row) for row in app.state.db.all("SELECT * FROM audit_log")]
        # Neither upload nor export may use temporary files (including XLSX worksheet XML).
        with patch("tempfile.NamedTemporaryFile", side_effect=AssertionError("Disk tempfile")), \
             patch("tempfile.SpooledTemporaryFile", side_effect=AssertionError("Spooling")), \
             patch("openpyxl.worksheet._writer.create_temporary_file", side_effect=AssertionError("Worksheet tempfile")):
            response = upload(client, token, content)
            assert response.status_code == 200, response.text
            location = response.json()["location"]
            run_id = location.rsplit("/", 1)[-1]
            run = app.state.runs.get(run_id, 1)
            assert run.kind == "agreements" and len(run.ready) == 2 and len(run.unresolved) == 1
            assert not hasattr(run, "workbook")
            assert app.state.runs.get(run_id, 999) is None
            review = client.get(location)
            assert "Included without a number" in review.text
            assert "Positive-balance entries" in review.text
            assert 'data-doctor-id="clinic"' in review.text
            assert 'dir="rtl"' in client.get(location + "?lang=ar").text
            assert client.post(location + "/export", data={"csrf_token": token}).status_code == 422
            for item in run.ready:
                result = client.put(f"{location}/messages/{item.recipient_key}/review",
                                    headers={"X-CSRF-Token": token}, json={"reviewed": True, "version": 1})
                assert result.status_code == 200
            result = client.put(location + "/messages/clinic", headers={"X-CSRF-Token": token},
                                json={"message": "=A1\nEdited clinic message", "version": 1})
            assert result.status_code == 200 and not result.json()["reviewed"]
            assert client.post(location + "/export", data={"csrf_token": token}).status_code == 422
            assert client.put(location + "/messages/clinic/review", headers={"X-CSRF-Token": token},
                              json={"reviewed": True, "version": 1}).status_code == 409
            assert client.put(location + "/messages/clinic/review", headers={"X-CSRF-Token": token},
                              json={"reviewed": True, "version": 2}).status_code == 200
            exported = client.post(location + "/export", data={"csrf_token": token})
            assert exported.status_code == 200
            assert "Agreements 2026-09-28.xlsx" in exported.headers["content-disposition"]
            sheet = load_workbook(io.BytesIO(exported.content), data_only=False).active
            assert sheet.max_row == 3 and sheet.max_column == 4
            assert sheet["D1"].value == "Massege Agreements 2026-09-28"
            assert sheet["A2"].value == "+12025550199" and sheet["A2"].data_type == "s"
            assert sheet["B3"].value == CLINIC_NAME and not sheet["A3"].value and not sheet["C3"].value
            assert sheet["D3"].value == "=A1\nEdited clinic message" and sheet["D3"].data_type == "s"
            assert sheet["D3"].alignment.wrap_text and sheet.freeze_panes == "A2"
            assert client.get(location).status_code == 404
        assert [tuple(row) for row in app.state.db.all("SELECT * FROM audit_log")] == before
        assert app.state.db.one("SELECT COUNT(*) AS n FROM audit_drafts")["n"] == 0


def test_sheets_cancel_logout_expiry_and_validation(app_settings):
    app = create_app(app_settings)
    content = workbook_bytes([("01", "Patient", CLINIC_NAME, 100, 0, 100)], multiple=True)
    with TestClient(app) as client:
        assert client.post("/agreements", content=content).status_code == 401
        login_and_change_password(client)
        token = csrf_from(client.get("/agreements"))
        assert upload(client, "bad", content).status_code == 403
        assert upload(client, token, content, "bad.xls").status_code == 422
        assert upload(client, token, content, report_date="bad").status_code == 422
        assert upload(client, token, b"invalid").status_code == 422
        assert client.post("/agreements", files={"file": ("a.xlsx", content)}).status_code == 415
        location = upload(client, token, content).json()["location"]
        run_id = location.split("/")[2]
        pending = app.state.runs.get(run_id, 1)
        assert isinstance(pending, PendingAgreementRun)
        assert "Second" in client.get(location).text
        assert client.post(location, data={"csrf_token": token, "sheet_name": "missing"}).status_code == 422
        response = client.post(location, data={"csrf_token": token, "sheet_name": "Second"})
        assert response.status_code == 200 and pending.workbook == b""
        assert app.state.runs.get(run_id, 1).sheet == "Second"
        client.post(f"/agreements/{run_id}/cancel", data={"csrf_token": token})
        assert app.state.runs.get(run_id, 1) is None
        location = upload(client, token, content).json()["location"]
        run_id = location.split("/")[2]
        app.state.runs.get(run_id, 1).expires_at = time.time() - 1
        assert client.get(location).status_code == 404
        upload(client, token, content)
        client.post("/logout", data={"csrf_token": token})
        assert not app.state.runs._runs


def test_operator_access_and_oversize(app_settings):
    from dataclasses import replace
    app = create_app(replace(app_settings, max_upload_bytes=100))
    with TestClient(app) as client:
        login_and_change_password(client)
        app.state.db.execute("UPDATE users SET role='operator' WHERE id=1")
        page = client.get("/agreements")
        assert page.status_code == 200
        assert upload(client, csrf_from(page), b"x" * 101).status_code == 413


def test_doctor_excel_downloads_large_reports_aliases_and_isolation(app_settings):
    app = create_app(app_settings)
    doctor_name = "د. طبيب تجريبي 20"
    rows = [(f"{index:05d}", f"Patient {index}", doctor_name, 1234.50) for index in range(600)]
    rows.extend([("00000", "Repeated patient", "Demo Alias 20", 20),
                 ("002", "Patient B", "Unknown / Doctor", 70),
                 ("003", "Patient C", "Unknown / Doctor", 0),
                 ("004", "Patient D", CLINIC_NAME, 100)])
    content = workbook_bytes(rows, HEADERS)
    with TestClient(app) as client:
        endpoint = "/agreements/missing/doctors/export"
        assert client.get(endpoint).status_code == 401
        login_and_change_password(client)
        doctor = app.state.db.one("SELECT * FROM doctors WHERE canonical_ar=?", (doctor_name,))
        app.state.db.execute("UPDATE doctors SET phone=NULL WHERE id=?", (doctor["id"],))
        app.state.db.execute("INSERT INTO doctor_aliases(doctor_id,alias,normalized_alias) VALUES(?,?,?)",
                             (doctor["id"], "Demo Alias 20", "Demo Alias 20"))
        page = client.get("/agreements")
        assert "Only these four columns" in page.text
        assert "Net · Invoiced" not in page.text
        token = csrf_from(page)
        before = [tuple(row) for row in app.state.db.all("SELECT * FROM audit_log")]
        with patch("tempfile.NamedTemporaryFile", side_effect=AssertionError("Disk tempfile")), \
             patch("tempfile.SpooledTemporaryFile", side_effect=AssertionError("Spooling")), \
             patch("openpyxl.worksheet._writer.create_temporary_file", side_effect=AssertionError("Worksheet tempfile")):
            response = upload(client, token, content)
            assert response.status_code == 200, response.text
            location = response.json()["location"]
            run_id = location.rsplit("/", 1)[-1]
            run = app.state.runs.get(run_id, 1)
            assert len(run.agreement_groups) == 3 and run.excluded_count == 1
            assert run.messages[0].status == "message_too_long"
            assert not run.can_export  # No message review needed for doctor Excel files.
            endpoint = f"/agreements/{run_id}/doctors/export"
            review = client.get(location)
            assert "Download all doctors (ZIP)" in review.text
            assert "Doctor Excel files" in review.text
            assert 'dir="rtl"' in client.get(location + "?lang=ar").text
            one = client.get(endpoint + "?doctor_index=0")
            assert one.status_code == 200
            assert one.headers["cache-control"] == "no-store"
            assert "filename*=UTF-8''" in one.headers["content-disposition"]
            sheet = load_workbook(io.BytesIO(one.content)).active
            assert [cell.value for cell in sheet[1]] == list(DISCUSSION_HEADERS)
            assert sheet.max_row == 602 and sheet.max_column == 8
            assert sheet["A2"].value == "00000" and sheet["A2"].data_type == "s"
            assert sheet["D2"].value == 1234.50 and sheet["D2"].data_type == "n"
            assert sheet["D2"].number_format == "#,##0.00"
            assert all(not sheet.cell(row, col).value for row in range(2, 603) for col in (5, 6, 7, 8))
            assert sheet["A602"].value == "00000" and sheet["C602"].value == "Demo Alias 20"
            assert sheet.freeze_panes == "A2" and sheet.auto_filter.ref == "A1:H602"
            all_doctors = client.get(endpoint)
            assert all_doctors.status_code == 200 and all_doctors.headers["content-type"] == "application/zip"
            with ZipFile(io.BytesIO(all_doctors.content)) as archive:
                assert len(archive.namelist()) == 3
                sheets = [load_workbook(io.BytesIO(archive.read(name))).active for name in archive.namelist()]
                assert sum(sheet.max_row - 1 for sheet in sheets) == 603
                assert any(sheet["C2"].value == "Unknown / Doctor" for sheet in sheets)
                assert any(sheet["C2"].value == CLINIC_NAME for sheet in sheets)
            assert app.state.runs.get(run_id, 1) is run  # Further downloads stay available.
            assert client.get(endpoint + "?doctor_index=-1").status_code == 404
            assert client.get(endpoint + "?doctor_index=3").status_code == 404
            run.user_id = 999
            assert client.get(endpoint).status_code == 404
            run.user_id = 1
            client.post(f"/agreements/{run_id}/cancel", data={"csrf_token": token})
            assert client.get(endpoint).status_code == 404
        assert [tuple(row) for row in app.state.db.all("SELECT * FROM audit_log")] == before
        assert app.state.db.one("SELECT COUNT(*) AS n FROM audit_drafts")["n"] == 0


def test_doctor_export_literal_text_and_unique_safe_filenames():
    groups = [AgreementGroup(str(index), name, None,
                            [AgreementRow(2, "=001", "=HYPERLINK(\"example\")", name, Decimal("80.25"))])
              for index, name in enumerate(("../دكتور/A", "..\\دكتور\\A"))]
    content, _ = export_all_doctor_agreements(groups, date(2026, 9, 28))
    with ZipFile(io.BytesIO(content)) as archive:
        names = archive.namelist()
        assert len(names) == len(set(names)) == 2
        assert all("/" not in name and "\\" not in name and "دكتور" in name for name in names)
        for name in names:
            sheet = load_workbook(io.BytesIO(archive.read(name)), data_only=False).active
            assert sheet["A2"].value == "=001" and sheet["A2"].data_type == "s"
            assert sheet["B2"].value.startswith("=HYPERLINK") and sheet["B2"].data_type == "s"


def test_empty_doctor_export_and_expiry(app_settings):
    app = create_app(app_settings)
    with TestClient(app) as client:
        login_and_change_password(client)
        token = csrf_from(client.get("/agreements"))
        response = upload(client, token, workbook_bytes([("1", "Patient", CLINIC_NAME, 0)], HEADERS))
        run_id = response.json()["location"].rsplit("/", 1)[-1]
        endpoint = f"/agreements/{run_id}/doctors/export"
        assert client.get(endpoint).status_code == 422
        run = app.state.runs.get(run_id, 1)
        run.expires_at = time.time() - 1
        assert client.get(endpoint).status_code == 404


def test_sessions_expire_without_another_request(app_settings):
    from dataclasses import replace
    app = create_app(replace(app_settings, run_ttl_seconds=0.1))
    with TestClient(app):
        pending = app.state.runs.add_pending_agreements(1, "test.xlsx", b"data", ["Balances"], date(2026, 9, 28))
        time.sleep(0.35)
        assert pending.id not in app.state.runs._runs
