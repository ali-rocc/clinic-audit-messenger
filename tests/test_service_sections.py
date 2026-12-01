import io
from datetime import datetime

import pytest
from openpyxl import Workbook

from app.parsing import WorkbookError, parse_workbook
from app.provider_names import is_non_doctor_label
from app.raw_parsing import parse_raw_workbook
from app.raw_audits import create_payload
from tests.test_parsing_and_generation import workbook_bytes


@pytest.mark.parametrize('label', ['اشعة الأسنان', 'قسم الاستقبال', 'أَشِعَّة الأَسْنَان', 'اشعه الاسنان',
                                  '\u200fقسم  الإستقبال', 'X-Ray', 'Reception', 'Radiology Department'])
def test_service_labels(label):
    assert is_non_doctor_label(label)


@pytest.mark.parametrize('label', ['د. طبيب جديد', 'طبيب تجريبي', 'Dr. New Doctor', 'د. تجريبي استقبال'])
def test_unknown_people_are_not_excluded(label):
    assert not is_non_doctor_label(label)


def raw_sections(sections):
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(['Treated', 'Clinic', 'Exit', 'Entry', 'Calling', 'Recepion', 'File', 'Patient'])
    for name, file_number in sections:
        sheet.append([name, '', '', '', '', '', 'Doctor name - إسم الطبيب', ''])
        sheet.append(['Yes', 'Clinic', datetime(2026, 9, 12, 12), '', '', '', file_number, 'Test patient'])
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def test_raw_service_sections_cannot_leak_into_previous_doctor():
    content = raw_sections([('اشعة الأسنان', 1), ('Doctor One', 2), ('قسم الاستقبال', 3), ('Doctor Two', 4)])
    parsed = parse_raw_workbook(content, 'report.xlsx')
    assert parsed.source_row_count == 4
    assert [(c.doctor, c.file_number) for c in parsed.candidates] == [('Doctor One', '2'), ('Doctor Two', '4')]
    assert 'Excluded 2' in parsed.warnings[0]
    payload = create_payload(parsed, 'report.xlsx', 'doctor_period', 10)
    assert len(payload['samples']) == 2


def test_prepared_workbook_excludes_same_service_labels():
    rows = [[datetime(2026, 9, 12), label, 'Test patient', i, True, True, True]
            for i, label in enumerate(['اشعة الأسنان', 'New Doctor', 'قسم الاستقبال'], 1)]
    parsed = parse_workbook(workbook_bytes(rows))
    assert [r.doctor for r in parsed.rows] == ['New Doctor']
    assert 'Excluded 2' in parsed.warnings[0]


def test_service_only_report_has_no_doctor_candidates():
    with pytest.raises(WorkbookError, match='no valid patient rows'):
        parse_raw_workbook(raw_sections([('قسم الاستقبال', 1)]), 'report.xlsx')
