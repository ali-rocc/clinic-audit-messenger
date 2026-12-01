"""Doctor leaderboard and editable, per-doctor Excel performance chart."""
from __future__ import annotations

from colorsys import hls_to_rgb
from datetime import date
from io import BytesIO
from math import ceil
from typing import Any

from openpyxl import Workbook
from openpyxl.chart import LineChart, Reference
from openpyxl.chart.axis import ChartLines, DateAxis
from openpyxl.chart.label import DataLabel, DataLabelList
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.chart.text import RichText
from openpyxl.drawing.text import CharacterProperties, Paragraph, ParagraphProperties
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


HEADER_FILL = PatternFill("solid", fgColor="17324D")
PERCENT_FORMAT = "0.0%"


def _text(sheet, row: int, text: str, columns: int = 14, *, bold: bool = False) -> None:
    sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=columns)
    cell = sheet.cell(row, 1, text)
    cell.data_type = "s"
    cell.font = Font(size=14 if row == 1 else 11, bold=bold, color="17324D")
    cell.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[row].height = 30


def _header(sheet, row: int, values: list[str], start_column: int = 1) -> None:
    for column, value in enumerate(values, start_column):
        cell = sheet.cell(row, column, value)
        cell.data_type = "s"
        cell.font = Font(color="FFFFFF", bold=True)
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    sheet.row_dimensions[row].height = 42


def _percentage(value: float | None) -> float | None:
    return value / 100 if value is not None else None


def _period_label(period: dict[str, str] | None) -> str:
    return f"Data time span: {period['start']} to {period['end']}" if period else "Data time span: No matching audit data"


def _doctor_color(doctor_id: int) -> str:
    # Doctor identity keeps its color when filters or leaderboard order change.
    rgb = hls_to_rgb((doctor_id * 0.618033988749895) % 1, 0.42, 0.72)
    return "".join(f"{round(component * 255):02X}" for component in rgb)


def _chart_text(size: int = 11, color: str = "334155", *, bold: bool = False) -> RichText:
    return RichText(p=[Paragraph(
        pPr=ParagraphProperties(defRPr=CharacterProperties(sz=size * 100, solidFill=color, b=bold)),
        endParaRPr=CharacterProperties(lang="en-US"),
    )])


def export_performance(data: dict[str, Any]) -> tuple[bytes, str]:
    workbook = Workbook()
    board = workbook.active
    board.title = "Doctor Leaderboard"
    performance = workbook.create_sheet("Performance")
    for sheet in (board, performance):
        sheet.sheet_view.showGridLines = False
        sheet.sheet_format.defaultRowHeight = 15

    _text(board, 1, "Doctor leaderboard", bold=True)
    _text(board, 2, _period_label(data["data_period"]))
    doctor = next((item["doctor"] for item in data["leaderboard"]
                   if item["doctor_id"] == data["doctor_id"]), str(data["doctor_id"])) if data["doctor_id"] else "All doctors"
    criterion = next((item["label_en"] for item in data["criteria"]
                      if item["id"] == data["criterion_id"]), data["criterion_id"]) if data["criterion_id"] else "All items"
    range_label = "All history" if data["range"] == "all" else f"{data['range']} days"
    filters = f"Period filter: {range_label} | Doctor: {doctor} | Checklist item: {criterion}"
    _text(board, 3, filters)
    _text(board, 4, "Ranked by readiness at the confirmed first check. Current completion includes later corrections. N/A is excluded; equal readiness scores share a rank.")
    headers = ["Rank", "Doctor", "Ready at first check", "Current completion", "Initially missing",
               "Completed later", "Reminded items", "Reminder events", "Verified after reminder",
               "Applicable first checks", "Applicable current checks", "Patients", "Latest audit period end"]
    _header(board, 6, headers)
    for row, item in enumerate(data["readiness_leaderboard"], 7):
        values = [item["rank"], item["doctor"], _percentage(item["readiness"]), _percentage(item["current"]),
                  item["first_no"], item["recovered"], item["reminded_items"], item["reminder_events"],
                  item["after_reminder"], item["first_applicable"], item["applicable"], item["patients"],
                  date.fromisoformat(item["latest_date"])]
        for column, value in enumerate(values, 1):
            cell = board.cell(row, column, value)
            if isinstance(value, str):
                cell.data_type = "s"
            cell.alignment = Alignment(vertical="center")
        board.cell(row, 3).number_format = board.cell(row, 4).number_format = PERCENT_FORMAT
        board.cell(row, 13).number_format = "yyyy-mm-dd"
    if not data["readiness_leaderboard"]:
        _text(board, 7, "No confirmed first-check grades available.")
    board.auto_filter.ref = f"A6:M{6 + len(data['readiness_leaderboard'])}"
    board.freeze_panes = "C7"
    board.column_dimensions["A"].width = 9
    board.column_dimensions["B"].width = 32
    for column in range(3, 14):
        board.column_dimensions[get_column_letter(column)].width = 20

    if data["legacy_leaderboard"]:
        row = board.max_row + 3
        _text(board, row, "Legacy audits — not ranked", bold=True)
        _text(board, row + 1, "These audits recorded finalization scores rather than confirmed first checks; they are excluded from the readiness chart and ranking.")
        _header(board, row + 2, ["Doctor", "At finalization", "Current completion"], start_column=2)
        for offset, item in enumerate(data["legacy_leaderboard"], row + 3):
            cell = board.cell(offset, 2, item["doctor"])
            cell.data_type = "s"
            for column, key in ((3, "baseline"), (4, "current")):
                board.cell(offset, column, _percentage(item[key])).number_format = PERCENT_FORMAT

    _text(performance, 1, "Doctor performance — readiness at first check", bold=True)
    _text(performance, 2, filters)
    trends = data["readiness_doctor_trends"]
    dates = sorted({point["date"] for doctor in trends for point in doctor["points"]})
    chart_height = max(16, min(28, 8 + len(trends) * 0.5))
    # Default rows are 15pt; leave space for the chart before its data-span caption.
    caption_row = 3 + ceil(chart_height * 72 / 2.54 / 15) + 1 if dates else 5
    _text(performance, caption_row, _period_label(data["readiness_data_period"]), bold=True)
    _text(performance, caption_row + 1,
          "Each line shows the percentage of applicable checklist items passed at the confirmed first check. N/A is excluded. Points combine audits ending on the same date using check counts.")
    _text(performance, caption_row + 2,
          "Dates are audit period ends. Each line's end label shows its latest graded percentage. Missing scores remain blank. Current completion is shown separately on the leaderboard.")
    performance.row_dimensions[caption_row + 1].height = 36
    performance.row_dimensions[caption_row + 2].height = 36
    data_row = caption_row + 4
    _header(performance, data_row, ["Audit period end", *[doctor["doctor"] for doctor in trends]])
    performance.column_dimensions["A"].width = 22
    for column, doctor in enumerate(trends, 2):
        performance.column_dimensions[get_column_letter(column)].width = 24
        scores = {point["date"]: point["readiness"] for point in doctor["points"]}
        performance.cell(data_row, column).font = Font(color=_doctor_color(doctor["doctor_id"]), bold=True)
        performance.cell(data_row, column).fill = PatternFill("solid", fgColor="F1F5F9")
        for row, day in enumerate(dates, data_row + 1):
            performance.cell(row, column, _percentage(scores.get(day))).number_format = PERCENT_FORMAT
    for row, day in enumerate(dates, data_row + 1):
        performance.cell(row, 1, date.fromisoformat(day)).number_format = "yyyy-mm-dd"
    if dates:
        chart = LineChart()
        chart.title = "Readiness at first check by doctor"
        chart.style = 13
        chart.width, chart.height = 34, chart_height
        chart.y_axis.title = "Applicable checks passed (%)"
        chart.y_axis.scaling.min, chart.y_axis.scaling.max = 0, 1
        chart.y_axis.numFmt = "0%"
        chart.y_axis.majorUnit = 0.1
        chart.y_axis.delete = False
        chart.y_axis.tickLblPos = "nextTo"
        chart.y_axis.majorTickMark = "out"
        chart.y_axis.txPr = _chart_text()
        gridlines = GraphicalProperties()
        gridlines.line.solidFill = "E2E8F0"
        gridlines.line.width = 9525
        chart.y_axis.majorGridlines = ChartLines(spPr=gridlines)
        chart.x_axis = DateAxis(axId=500, crossAx=chart.y_axis.axId)
        chart.x_axis.title = "Audit period end"
        chart.x_axis.number_format = "yyyy-mm-dd"
        chart.x_axis.majorTimeUnit = "days"
        chart.x_axis.delete = False
        chart.x_axis.tickLblPos = "low"
        chart.x_axis.txPr = _chart_text()
        chart.y_axis.crossAx = chart.x_axis.axId
        chart.display_blanks = "gap"
        chart.legend.position = "r"
        chart.legend.txPr = _chart_text()
        chart.add_data(Reference(performance, min_col=2, max_col=len(trends) + 1,
                                 min_row=data_row, max_row=data_row + len(dates)), titles_from_data=True)
        chart.set_categories(Reference(performance, min_col=1, min_row=data_row + 1,
                                       max_row=data_row + len(dates)))
        for column, (series, doctor) in enumerate(zip(chart.series, trends), 2):
            color = _doctor_color(doctor["doctor_id"])
            series.graphicalProperties.line.solidFill = color
            series.graphicalProperties.line.width = 38100
            series.marker.symbol, series.marker.size = "circle", 6
            series.marker.graphicalProperties.solidFill = color
            series.marker.graphicalProperties.line.solidFill = color
            series.smooth = False
            graded_points = [index for index in range(len(dates))
                             if performance.cell(data_row + 1 + index, column).value is not None]
            if graded_points:
                # Label the doctor's own last score, even if other doctors have later audits.
                series.dLbls = DataLabelList(showVal=False, showSerName=False, showCatName=False,
                                            showLegendKey=False, numFmt=PERCENT_FORMAT)
                series.dLbls.dLbl.append(DataLabel(
                    idx=graded_points[-1], showVal=True, dLblPos="r", numFmt=PERCENT_FORMAT,
                    txPr=_chart_text(color=color, bold=True),
                ))
        performance.add_chart(chart, "A3")
        performance.auto_filter.ref = f"A{data_row}:{get_column_letter(len(trends) + 1)}{data_row + len(dates)}"
    else:
        _text(performance, 3, "No confirmed first-check data for the selected filters.")

    output = BytesIO()
    workbook.save(output)
    period = data["data_period"]
    filename = f"Doctor Performance {period['start']} to {period['end']}.xlsx" if period else "Doctor Performance.xlsx"
    return output.getvalue(), filename
