from __future__ import annotations

import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from app.messaging import period_label
from app.runs import ActiveRun


def export_run(run: ActiveRun) -> tuple[bytes, str]:
    if run.kind == "agreements":
        from app.agreement_export import export_agreements
        return export_agreements(run)
    label = period_label(run.start_date, run.end_date)
    workbook = Workbook()
    ws = workbook.active
    ws.title = "Sheet1"
    headers = [
        "WhatsApp Number(with country code)",
        "First Name",
        "Last Name",
        f"Massege {label}",
    ]
    ws.append(headers)
    fill = PatternFill("solid", fgColor="17324D")
    for cell in ws[1]:
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = fill
        cell.alignment = Alignment(vertical="center")
    for item in run.ready:
        doctor = item.doctor
        if not doctor:
            continue
        ws.append([doctor.phone, doctor.first_name, doctor.last_name, item.message])
        row = ws.max_row
        ws.cell(row, 1).number_format = "@"
        ws.cell(row, 4).alignment = Alignment(wrap_text=True, vertical="top")
    ws.column_dimensions["A"].width = 40
    ws.column_dimensions["B"].width = 20
    ws.column_dimensions["C"].width = 20
    ws.column_dimensions["D"].width = 60
    ws.freeze_panes = "A2"
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue(), f"WAPlusSenderTemplate {label}.xlsx"
