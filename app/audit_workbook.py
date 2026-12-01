from __future__ import annotations

import io
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any

from openpyxl import Workbook
from openpyxl.formatting.rule import ColorScaleRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from app.raw_audits import payload_criteria, sample_answer


BASE_HEADERS = ["التاريخ", "الطبيب", "اسم المريض", "رقم الملف"]
TIME_HEADERS = ["النداء", "الدخول", "الخروج"]
LEGACY_SUMMARY_HEADERS = [
    "الطبيب", "إجمالي المواعيد العشوائية", "كتابة الملاحظات (عينة)", "نسبة الالتزام",
    "توقيع الاقرار (عينة)", "نسبة الالتزام", "توقيع الخطة العلاجية (عينة)",
    "نسبة الالتزام", "مواعيد عشوائية منطبقة (الاقرار)", "مواعيد عشوائية منطبقة (الخطة)",
]


def detailed_period_label(start: date, end: date) -> str:
    if start.year == end.year and start.month == end.month:
        return f"{start.day:02d}-{end.day:02d} {end:%b}"
    return f"{start:%d%b}-{end:%d%b}"


def _natural(value: str) -> tuple[Any, ...]:
    return tuple(int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", value))


def _excel_file_number(value: str) -> int | str:
    if value.isdigit() and (value == "0" or not value.startswith("0")):
        return int(value)
    return value


def _excel_audit_value(value: str | None) -> bool | str:
    if value == "yes":
        return True
    if value == "no":
        return False
    return "N/A"


def _formula_range(column: int, last_row: int) -> str:
    letter = get_column_letter(column)
    return f"${letter}$2:${letter}${last_row}"


def _cache_formula_results(content: bytes, values: dict[str, int | float | str]) -> bytes:
    """Populate formula caches so previewers show diligence metrics before recalculation."""
    namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ET.register_namespace("", namespace)
    source = io.BytesIO(content)
    output = io.BytesIO()
    with zipfile.ZipFile(source, "r") as archive, zipfile.ZipFile(output, "w") as target:
        for info in archive.infolist():
            data = archive.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                root = ET.fromstring(data)
                for cell in root.findall(f".//{{{namespace}}}c"):
                    coordinate = cell.get("r")
                    if coordinate not in values or cell.find(f"{{{namespace}}}f") is None:
                        continue
                    cached = values[coordinate]
                    value_node = cell.find(f"{{{namespace}}}v")
                    if value_node is None:
                        value_node = ET.SubElement(cell, f"{{{namespace}}}v")
                    if isinstance(cached, str):
                        cell.set("t", "str")
                        value_node.text = cached
                    else:
                        cell.attrib.pop("t", None)
                        value_node.text = str(cached)
                data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            target.writestr(info, data)
    return output.getvalue()


def generate_detailed_workbook(payload: dict[str, Any]) -> tuple[bytes, str]:
    start = date.fromisoformat(payload["period_start"])
    end = date.fromisoformat(payload["period_end"])
    label = detailed_period_label(start, end)
    criteria = payload_criteria(payload)
    samples = sorted(
        payload["samples"],
        key=lambda item: (
            item["candidate"]["doctor_order"], item["candidate"]["visit_date"],
            item["candidate"].get("sort_time", ""), _natural(item["candidate"]["file_number"]),
        ),
    )

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = f"متابعة {label}"[:31]
    worksheet.sheet_view.rightToLeft = True
    worksheet.freeze_panes = "A2"
    worksheet.page_setup.orientation = "landscape"
    worksheet.sheet_properties.pageSetUpPr.fitToPage = True
    worksheet.page_setup.fitToWidth = 1
    worksheet.page_setup.fitToHeight = 0

    navy, blue, white = "17324D", "2168F3", "FFFFFF"
    pale_blue, pale_gray = "EAF1FA", "F4F6F8"
    line = Side(style="thin", color="D7DEE7")
    border = Border(left=line, right=line, top=line, bottom=line)
    header_fill = PatternFill("solid", fgColor=navy)
    summary_fill = PatternFill("solid", fgColor=blue)

    headers = [*BASE_HEADERS, *[item["label_ar"] for item in criteria], *TIME_HEADERS]
    for column, title in enumerate(headers, 1):
        cell = worksheet.cell(1, column, title)
        cell.fill, cell.font, cell.border = header_fill, Font(color=white, bold=True), border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    worksheet.row_dimensions[1].height = 34

    for row_number, sample in enumerate(samples, 2):
        candidate = sample["candidate"]
        values = [
            date.fromisoformat(candidate["visit_date"]), candidate["doctor"], candidate["patient"],
            _excel_file_number(candidate["file_number"]),
            *[_excel_audit_value(sample_answer(sample, item["id"])) for item in criteria],
            candidate.get("calling", ""), candidate.get("entry", ""), candidate.get("exit", ""),
        ]
        for column, value in enumerate(values, 1):
            cell = worksheet.cell(row_number, column, value)
            cell.border = border
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=column in (2, 3))
            if row_number % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="FAFBFC")
        worksheet.cell(row_number, 1).number_format = "yyyy/mm/dd"

    last_data_row = max(2, len(samples) + 1)
    last_data_column = len(headers)
    worksheet.auto_filter.ref = f"A1:{get_column_letter(last_data_column)}{last_data_row}"
    validation = DataValidation(type="list", formula1='"TRUE,FALSE,N/A"', allow_blank=False)
    worksheet.add_data_validation(validation)
    for column in range(5, 5 + len(criteria)):
        validation.add(f"{get_column_letter(column)}2:{get_column_letter(column)}{last_data_row}")

    widths = [14.5, 27, 29, 13] + [19] * len(criteria) + [13, 13, 13]
    for column, width in enumerate(widths, 1):
        worksheet.column_dimensions[get_column_letter(column)].width = width
    summary_start = last_data_column + 3
    worksheet.column_dimensions[get_column_letter(last_data_column + 1)].width = 3
    worksheet.column_dimensions[get_column_letter(last_data_column + 2)].width = 3

    doctors: list[str] = []
    for sample in samples:
        doctor = sample["candidate"]["doctor"]
        if doctor not in doctors:
            doctors.append(doctor)
    first_summary_row = 4
    last_summary_row = first_summary_row + len(doctors) - 1
    total_row = last_summary_row + 1
    period_row = total_row + 3
    doctor_data = _formula_range(2, last_data_row)

    legacy = [item["id"] for item in criteria] == ["progress", "consent", "plan"]
    if legacy:
        summary_headers = LEGACY_SUMMARY_HEADERS
    else:
        summary_headers = ["الطبيب", "إجمالي العينات"]
        for item in criteria:
            summary_headers.extend([
                f"{item['label_ar']} — منطبق", f"{item['label_ar']} — مكتمل", f"{item['label_ar']} — نسبة الالتزام",
            ])
    summary_end = summary_start + len(summary_headers) - 1
    title_end = summary_start + 7 if legacy else summary_end
    worksheet.merge_cells(start_row=1, start_column=summary_start, end_row=1, end_column=title_end)
    title_cell = worksheet.cell(1, summary_start, "نسبة التزام الأطباء خلال الفترة — عينات عشوائية")
    title_cell.fill, title_cell.font = header_fill, Font(color=white, bold=True, size=13)
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    worksheet.merge_cells(start_row=2, start_column=summary_start, end_row=2, end_column=title_end)
    period_cell = worksheet.cell(2, summary_start)
    period_letter = get_column_letter(summary_start + 1)
    period_cell.value = f'="الفترة: "&TEXT({period_letter}{period_row},"yyyy/mm/dd")&" - "&TEXT({period_letter}{period_row + 1},"yyyy/mm/dd")'
    period_cell.fill, period_cell.font = PatternFill("solid", fgColor=pale_blue), Font(bold=True, color=navy)
    period_cell.alignment = Alignment(horizontal="center")

    for offset, title in enumerate(summary_headers, summary_start):
        cell = worksheet.cell(3, offset, title)
        cell.fill, cell.font, cell.border = summary_fill, Font(color=white, bold=True), border
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    worksheet.row_dimensions[3].height = 48

    percentage_columns: list[int] = []
    formula_values: dict[str, int | float | str] = {
        period_cell.coordinate: f"الفترة: {start:%Y/%m/%d} - {end:%Y/%m/%d}",
    }
    doctor_samples = {
        doctor: [sample for sample in samples if sample["candidate"]["doctor"] == doctor]
        for doctor in doctors
    }
    for row_number, doctor in enumerate(doctors, first_summary_row):
        dentist_samples = doctor_samples[doctor]
        worksheet.cell(row_number, summary_start, doctor)
        total_cell = worksheet.cell(row_number, summary_start + 1, f'=COUNTIFS({doctor_data},{get_column_letter(summary_start)}{row_number})')
        formula_values[total_cell.coordinate] = len(dentist_samples)
        if legacy:
            # Preserve the reference M:V layout for the original checklist.
            for index, data_column in enumerate((5, 6, 7)):
                completed_column = summary_start + 2 + index * 2
                percent_column = completed_column + 1
                applicable_column = summary_start + 8 + (index - 1) if index else None
                audit_range = _formula_range(data_column, last_data_row)
                completed_cell = worksheet.cell(row_number, completed_column, f'=COUNTIFS({doctor_data},${get_column_letter(summary_start)}{row_number},{audit_range},TRUE)')
                criterion_id = criteria[index]["id"]
                completed_value = sum(sample_answer(sample, criterion_id) == "yes" for sample in dentist_samples)
                applicable_value = sum(sample_answer(sample, criterion_id) != "na" for sample in dentist_samples)
                formula_values[completed_cell.coordinate] = completed_value
                if index == 0:
                    denominator = f"{get_column_letter(summary_start + 1)}{row_number}"
                    denominator_value = len(dentist_samples)
                else:
                    denominator = f"{get_column_letter(applicable_column)}{row_number}"
                    denominator_value = applicable_value
                    applicable_cell = worksheet.cell(row_number, applicable_column, f'=COUNTIFS({doctor_data},${get_column_letter(summary_start)}{row_number},{audit_range},"<>N/A")')
                    formula_values[applicable_cell.coordinate] = applicable_value
                percent_cell = worksheet.cell(row_number, percent_column, f'=IFERROR({get_column_letter(completed_column)}{row_number}/{denominator},"-")')
                formula_values[percent_cell.coordinate] = completed_value / denominator_value if denominator_value else "-"
                percentage_columns.append(percent_column)
        else:
            for index, _criterion in enumerate(criteria):
                data_column = 5 + index
                applicable = summary_start + 2 + index * 3
                completed, percent = applicable + 1, applicable + 2
                audit_range = _formula_range(data_column, last_data_row)
                doctor_ref = f"${get_column_letter(summary_start)}{row_number}"
                criterion_id = criteria[index]["id"]
                applicable_value = sum(sample_answer(sample, criterion_id) != "na" for sample in dentist_samples)
                completed_value = sum(sample_answer(sample, criterion_id) == "yes" for sample in dentist_samples)
                applicable_cell = worksheet.cell(row_number, applicable, f'=COUNTIFS({doctor_data},{doctor_ref},{audit_range},"<>N/A")')
                completed_cell = worksheet.cell(row_number, completed, f'=COUNTIFS({doctor_data},{doctor_ref},{audit_range},TRUE)')
                percent_cell = worksheet.cell(row_number, percent, f'=IFERROR({get_column_letter(completed)}{row_number}/{get_column_letter(applicable)}{row_number},"-")')
                formula_values[applicable_cell.coordinate] = applicable_value
                formula_values[completed_cell.coordinate] = completed_value
                formula_values[percent_cell.coordinate] = completed_value / applicable_value if applicable_value else "-"
                percentage_columns.append(percent)
        for column in range(summary_start, summary_end + 1):
            cell = worksheet.cell(row_number, column)
            cell.border = border
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=column == summary_start)
            if row_number % 2 == 0:
                cell.fill = PatternFill("solid", fgColor=pale_gray)

    worksheet.cell(total_row, summary_start, "الإجمالي")
    for column in range(summary_start + 1, summary_end + 1):
        letter = get_column_letter(column)
        is_percent = (legacy and column in (summary_start + 3, summary_start + 5, summary_start + 7)) or (not legacy and (column - summary_start - 1) % 3 == 0)
        if is_percent:
            completed_letter = get_column_letter(column - 1)
            if legacy:
                denominator_column = summary_start + 1 if column == summary_start + 3 else summary_start + 8 + ((column - (summary_start + 5)) // 2)
                denominator_letter = get_column_letter(denominator_column)
            else:
                denominator_letter = get_column_letter(column - 2)
            cell = worksheet.cell(total_row, column, f'=IFERROR({completed_letter}{total_row}/{denominator_letter}{total_row},"-")')
            numerator = sum(float(formula_values.get(f"{completed_letter}{row}", 0)) for row in range(first_summary_row, total_row))
            denominator = sum(float(formula_values.get(f"{denominator_letter}{row}", 0)) for row in range(first_summary_row, total_row))
            formula_values[cell.coordinate] = numerator / denominator if denominator else "-"
        else:
            cell = worksheet.cell(total_row, column, f"=SUM({letter}{first_summary_row}:{letter}{last_summary_row})")
            formula_values[cell.coordinate] = sum(float(formula_values.get(f"{letter}{row}", 0)) for row in range(first_summary_row, total_row))
    for column in range(summary_start, summary_end + 1):
        cell = worksheet.cell(total_row, column)
        cell.fill, cell.font, cell.border = header_fill, Font(color=white, bold=True), border
        cell.alignment = Alignment(horizontal="center", vertical="center")

    unique_percent_columns = sorted(set(percentage_columns))
    for column in unique_percent_columns:
        for row_number in range(first_summary_row, total_row + 1):
            worksheet.cell(row_number, column).number_format = "0.0%"
        if doctors:
            letter = get_column_letter(column)
            worksheet.conditional_formatting.add(
                f"{letter}{first_summary_row}:{letter}{last_summary_row}",
                ColorScaleRule(start_type="num", start_value=0, start_color="F8696B", mid_type="num", mid_value=.5,
                               mid_color="FFEB84", end_type="num", end_value=1, end_color="63BE7B"),
            )

    worksheet.cell(period_row, summary_start, "بداية الفترة")
    worksheet.cell(period_row, summary_start + 1, start)
    worksheet.cell(period_row + 1, summary_start, "نهاية الفترة")
    worksheet.cell(period_row + 1, summary_start + 1, end)
    worksheet.cell(period_row, summary_start + 1).number_format = "yyyy/mm/dd"
    worksheet.cell(period_row + 1, summary_start + 1).number_format = "yyyy/mm/dd"
    for column in range(summary_start, summary_end + 1):
        worksheet.column_dimensions[get_column_letter(column)].width = 34 if column == summary_start else 17

    metadata = workbook.create_sheet("_audit_metadata")
    metadata["A1"] = "audit-messenger-metadata-v2"
    metadata.append(["criterion_id", "column_number", "label_en", "label_ar"])
    for index, criterion in enumerate(criteria, 5):
        metadata.append([criterion["id"], index, criterion["label_en"], criterion["label_ar"]])
    metadata.sheet_state = "hidden"

    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True
    workbook.calculation.calcMode = "auto"
    output = io.BytesIO()
    workbook.save(output)
    content = _cache_formula_results(output.getvalue(), formula_values)
    return content, f"متابعة الاطباء تفصيلية {label}.xlsx"
