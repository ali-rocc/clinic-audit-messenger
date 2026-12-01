from __future__ import annotations

import io
from datetime import datetime

import pytest
from openpyxl import Workbook

from app.messaging import generate_messages, period_label
from app.parsing import MultipleSheetsError, WorkbookError, parse_workbook
from app.directory import normalize_phone


HEADERS = ["التاريخ", "الطبيب", "اسم المريض", "رقم الملف", "كتابة الملاحظات", "توقيع الاقرار", "توقيع الخطة العلاجية"]


def workbook_bytes(rows, second_sheet=False) -> bytes:
    workbook = Workbook()
    ws = workbook.active
    ws.title = "Audit"
    ws.append(HEADERS)
    for row in rows:
        ws.append(row)
    if second_sheet:
        other = workbook.create_sheet("Audit 2")
        other.append(HEADERS)
        other.append(rows[0])
    stream = io.BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def test_tri_state_and_deduplicated_bullets(database):
    rows = [
        [datetime(2026, 8, 22), "د. طبيب تجريبي 01", "ignored", 20, True, "N/A", False],
        [datetime(2026, 8, 22), "د. طبيب تجريبي 01", "ignored", 20, True, "N/A", False],
        [datetime(2026, 8, 23), "د. طبيب تجريبي 01", "ignored", 3, True, "N/A", True],
    ]
    parsed = parse_workbook(workbook_bytes(rows))
    result = generate_messages(parsed, database)
    message = result.messages[0].message
    assert "✅ *Progress Note:*" in message
    assert "➖ *Consent Signature:*" in message
    assert "❌ *Treatment Plan Signature:*" in message
    assert message.count("File #20 (2026/08/22)") == 1
    assert result.warnings


def test_invalid_status_reports_exact_cell():
    content = workbook_bytes([[datetime(2026, 8, 22), "Doctor", "ignored", 1, "maybe", True, True]])
    with pytest.raises(WorkbookError) as raised:
        parse_workbook(content)
    assert raised.value.issues[0].sheet == "Audit"
    assert raised.value.issues[0].column == "E2"


def test_multiple_audit_sheets_require_selection():
    row = [datetime(2026, 8, 22), "Doctor", "ignored", 1, True, True, True]
    with pytest.raises(MultipleSheetsError):
        parse_workbook(workbook_bytes([row], second_sheet=True))


def test_unknown_doctor_is_never_fuzzy_matched(database):
    row = [datetime(2026, 8, 22), "د. طبيب تجريبي 01 مختلف", "ignored", 1, True, True, True]
    result = generate_messages(parse_workbook(workbook_bytes([row])), database)
    assert result.messages[0].status == "unmatched"
    assert result.messages[0].doctor is None


def test_cross_month_period_label():
    from datetime import date
    assert period_label(date(2026, 8, 28), date(2026, 9, 3)) == "28Aug-03Sep"


def test_phone_normalization_detects_format_equivalence():
    assert normalize_phone("+12025550101") == normalize_phone("+1-202-555-0101")
    with pytest.raises(ValueError):
        normalize_phone("02025550101")
