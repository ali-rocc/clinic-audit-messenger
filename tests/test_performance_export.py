from __future__ import annotations

from datetime import date, datetime, timedelta
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import first_checks
from app.main import create_app
from app.performance import PerformanceRepository
from app.performance_export import export_performance
from tests.test_first_checks import tracked_payload
from tests.test_performance import performance_payload
from tests.test_web import login_and_change_password


def add_audit(repository, audit_id, values, start, end, *, legacy=False, correct=False):
    payload = tracked_payload(values)
    payload.update(period_start=start.isoformat(), period_end=end.isoformat())
    if legacy:
        payload.pop("first_check_version")
    else:
        for sample in payload["samples"]:
            first_checks.confirm_first_check(payload, sample["id"], 1)
    if correct:
        for sample in payload["samples"]:
            sample["answers"]["custom"] = "yes"
    repository.finalize(audit_id, 1, payload)


@pytest.fixture()
def export_history(database):
    doctors = [row["id"] for row in database.all("SELECT id FROM doctors ORDER BY id LIMIT 4")]
    a, b, c, d = doctors
    database.execute("UPDATE doctors SET salutation='=1+1' WHERE id=?", (a,))
    today = date.today()
    repository = PerformanceRepository(database)
    early_start, early_end = today - timedelta(days=20), today - timedelta(days=15)
    recent_start, recent_end = today - timedelta(days=2), today - timedelta(days=1)
    add_audit(repository, "early", {a: ["yes", "no"], b: ["yes"] * 3 + ["no"], c: ["na"]}, early_start, early_end)
    add_audit(repository, "same-end", {a: ["yes"] * 3}, early_end, early_end)
    add_audit(repository, "recent", {a: ["no", "no"], c: ["yes"]}, recent_start, recent_end, correct=True)
    add_audit(repository, "legacy", {a: ["yes"], d: ["yes"]}, today - timedelta(days=70), today - timedelta(days=60), legacy=True)
    add_audit(repository, "future", {b: ["no"]}, today, today + timedelta(days=1))
    return repository, doctors, early_start, early_end, recent_start, recent_end


def test_export_has_two_sheets_native_chart_and_matching_leaderboard(export_history):
    repository, doctors, early_start, early_end, recent_start, recent_end = export_history
    data = repository.dashboard("all")
    content, filename = export_performance(data)
    workbook = load_workbook(BytesIO(content))
    assert workbook.sheetnames == ["Doctor Leaderboard", "Performance"]
    board, performance = workbook.worksheets
    assert board.freeze_panes == "C7"
    for row, item in enumerate(data["readiness_leaderboard"], 7):
        assert board.cell(row, 1).value == item["rank"]
        assert board.cell(row, 2).value == item["doctor"]
        assert board.cell(row, 3).value == (item["readiness"] / 100 if item["readiness"] is not None else None)
        assert board.cell(row, 4).value == item["current"] / 100
        assert board.cell(row, 9).value == item["after_reminder"]
        assert board.cell(row, 10).value == item["first_applicable"]
        assert board.cell(row, 11).value == item["applicable"]
        assert board.cell(row, 12).value == item["patients"]
    assert any(cell.value == "Legacy audits — not ranked" for row in board for cell in row)
    formula_name = next(cell for row in board for cell in row if cell.value == "=1+1")
    assert formula_name.data_type == "s"
    assert filename.endswith(f"to {recent_end}.xlsx")

    chart, = performance._charts
    assert len(chart.series) == 3  # Legacy-only doctor and future audit are excluded.
    colors = [series.graphicalProperties.line.solidFill.srgbClr for series in chart.series]
    assert len(set(colors)) == 3
    assert all(series.marker.symbol == "circle" for series in chart.series)
    assert chart.y_axis.scaling.min == 0 and chart.y_axis.scaling.max == 1
    assert chart.display_blanks == "gap"
    caption = next(cell for row in performance for cell in row if str(cell.value).startswith("Data time span:"))
    assert caption.value == f"Data time span: {early_start} to {recent_end}"
    assert caption.row > chart.anchor._from.row + chart.anchor.ext.cy / 190500
    data_header = next(cell.row for row in performance for cell in row if cell.value == "Audit period end")
    assert performance.cell(data_header + 1, 1).value == datetime.combine(early_end, datetime.min.time())
    assert performance.cell(data_header + 2, 1).value == datetime.combine(recent_end, datetime.min.time())
    doctor_columns = {performance.cell(data_header, column).value: column for column in range(2, 5)}
    column_a = doctor_columns["=1+1"]
    assert performance.cell(data_header, column_a).data_type == "s"
    assert performance.cell(data_header + 1, column_a).value == 0.8  # Weighted counts: 4 yes / 5.
    assert performance.cell(data_header + 2, column_a).value == 0  # Corrections don't change readiness.
    name_b = next(item["doctor"] for item in data["readiness_leaderboard"] if item["doctor_id"] == doctors[1])
    name_c = next(item["doctor"] for item in data["readiness_leaderboard"] if item["doctor_id"] == doctors[2])
    assert performance.cell(data_header + 2, doctor_columns[name_b]).value is None
    assert performance.cell(data_header + 1, doctor_columns[name_c]).value is None
    with ZipFile(BytesIO(content)) as archive:
        xml = ET.fromstring(archive.read("xl/charts/chart1.xml"))
        namespace = {"c": "http://schemas.openxmlformats.org/drawingml/2006/chart"}
        assert xml.find(".//c:dateAx", namespace) is not None
        assert len(xml.findall(".//c:lineChart/c:ser", namespace)) == 3


def test_export_filters_adjust_series_and_actual_data_period(export_history):
    repository, doctors, _, _, recent_start, recent_end = export_history
    data = repository.dashboard("14", doctors[0], "custom")
    assert data["readiness_data_period"] == {"start": str(recent_start), "end": str(recent_end)}
    assert len(data["readiness_doctor_trends"]) == 1
    content, _ = export_performance(data)
    performance = load_workbook(BytesIO(content))["Performance"]
    assert len(performance._charts[0].series) == 1
    assert any(cell.value == f"Data time span: {recent_start} to {recent_end}" for row in performance for cell in row)
    all_color = load_workbook(BytesIO(export_performance(repository.dashboard("all"))[0]))["Performance"]._charts[0].series
    doctor_position = next(index for index, item in enumerate(repository.dashboard("all")["readiness_doctor_trends"])
                           if item["doctor_id"] == doctors[0])
    assert performance._charts[0].series[0].graphicalProperties.line.solidFill == all_color[doctor_position].graphicalProperties.line.solidFill


@pytest.mark.parametrize("range_key", ["all", "14"])
def test_readable_chart_labels_latest_graded_score_and_percentage_axis(export_history, range_key):
    repository, _, early_start, _, recent_start, recent_end = export_history
    data = repository.dashboard(range_key)
    content, _ = export_performance(data)
    sheet = load_workbook(BytesIO(content))["Performance"]
    chart, = sheet._charts
    assert chart.y_axis.numFmt.formatCode == "0%"
    assert chart.y_axis.majorUnit == 0.1
    assert chart.y_axis.delete is False and chart.y_axis.tickLblPos == "nextTo"
    assert chart.y_axis.txPr.p[0].pPr.defRPr.sz >= 1100
    with ZipFile(BytesIO(content)) as archive:
        xml = ET.fromstring(archive.read("xl/charts/chart1.xml"))
    namespace = {"c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
                 "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    series_xml = xml.findall(".//c:lineChart/c:ser", namespace)
    dates = sorted({point["date"] for doctor in data["readiness_doctor_trends"] for point in doctor["points"]})
    header = next(cell.row for row in sheet for cell in row if cell.value == "Audit period end")
    for column, (series, doctor, element) in enumerate(zip(chart.series, data["readiness_doctor_trends"], series_xml), 2):
        graded = [point for point in doctor["points"] if point["readiness"] is not None]
        if not graded:
            assert series.dLbls is None
            assert element.find("c:dLbls", namespace) is None
            continue
        label, = series.dLbls.dLbl
        assert label.idx == dates.index(graded[-1]["date"])
        assert sheet.cell(header + 1 + label.idx, column).value == graded[-1]["readiness"] / 100
        assert label.showVal is True and label.dLblPos == "r"
        assert label.numFmt == "0.0%"
        assert label.txPr.p[0].pPr.defRPr.b is True
        assert label.txPr.p[0].pPr.defRPr.solidFill.srgbClr == series.graphicalProperties.line.solidFill.srgbClr
        assert element.find("c:dLbls/c:showVal", namespace).get("val") == "0"
        assert len(element.findall("c:dLbls/c:dLbl", namespace)) == 1
        assert element.find("c:dLbls/c:dLbl/c:numFmt", namespace).get("formatCode") == "0.0%"
    expected_start = early_start if range_key == "all" else recent_start
    caption = next(cell for row in sheet for cell in row if str(cell.value).startswith("Data time span:"))
    assert caption.value == f"Data time span: {expected_start} to {recent_end}"
    assert caption.row > chart.anchor._from.row + chart.anchor.ext.cy / 190500


def test_doctor_trend_respects_checklist_filter(database):
    doctor = database.one("SELECT id FROM doctors LIMIT 1")["id"]
    payload = performance_payload(doctor)
    payload.update(first_check_version=1, status="in_progress", period_start=str(date.today()), period_end=str(date.today()))
    for sample in payload["samples"]:
        first_checks.confirm_first_check(payload, sample["id"], 1)
    repository = PerformanceRepository(database)
    repository.finalize("criteria", 1, payload)
    assert repository.dashboard("all", doctor, "plan")["readiness_doctor_trends"][0]["points"][0]["readiness"] == 50
    assert repository.dashboard("all", doctor, "progress")["readiness_doctor_trends"][0]["points"][0]["readiness"] == 100


@pytest.mark.parametrize("kind", ["empty", "legacy", "all-na"])
def test_export_handles_no_data_legacy_only_and_ungraded(database, kind):
    repository = PerformanceRepository(database)
    doctor = database.one("SELECT id FROM doctors LIMIT 1")["id"]
    if kind != "empty":
        add_audit(repository, kind, {doctor: ["na"] if kind == "all-na" else ["yes"]},
                  date.today(), date.today(), legacy=kind == "legacy")
    content, _ = export_performance(repository.dashboard("all"))
    workbook = load_workbook(BytesIO(content))
    performance = workbook["Performance"]
    if kind == "all-na":
        assert len(performance._charts[0].series) == 1
        assert performance._charts[0].series[0].dLbls is None
        header = next(cell.row for row in performance for cell in row if cell.value == "Audit period end")
        assert performance.cell(header + 1, 2).value is None
        assert workbook["Doctor Leaderboard"].cell(7, 1).value is None
    else:
        assert not performance._charts
        assert performance["A5"].value == "Data time span: No matching audit data"
        assert "No confirmed first-check data" in performance["A3"].value


def test_download_is_admin_only_and_serves_filtered_xlsx(app_settings):
    app = create_app(app_settings)
    with TestClient(app) as client:
        unauthenticated = client.get("/admin/performance/export", follow_redirects=False)
        assert unauthenticated.status_code == 303 and unauthenticated.headers["location"] == "/login"
        login_and_change_password(client)
        doctor = app.state.db.one("SELECT id FROM doctors LIMIT 1")["id"]
        add_audit(app.state.performance, "download", {doctor: ["yes", "no"]}, date.today(), date.today())
        for language, label in (("en", "Export Excel"), ("ar", "تصدير Excel")):
            page = client.get(f"/admin/performance?lang={language}")
            assert label in page.text and 'formaction="/admin/performance/export"' in page.text
        response = client.get(f"/admin/performance/export?range=all&doctor_id={doctor}&criterion_id=custom")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        assert "attachment;" in response.headers["content-disposition"]
        assert response.headers["cache-control"] == "no-store"
        workbook = load_workbook(BytesIO(response.content))
        assert workbook["Doctor Leaderboard"].cell(7, 3).value == 0.5
        assert len(workbook["Performance"]._charts[0].series) == 1
        no_match = client.get("/admin/performance/export?range=all&criterion_id=missing")
        assert no_match.status_code == 200
        assert not load_workbook(BytesIO(no_match.content))["Performance"]._charts
        assert client.get("/admin/performance/export?doctor_id=invalid").status_code == 422
        assert client.get("/admin/performance/export?doctor_id=&criterion_id=&range=invalid").status_code == 200
        app.state.db.execute("UPDATE users SET role='operator' WHERE id=1")
        assert client.get("/admin/performance/export").status_code == 403
