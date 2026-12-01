"""Minimal inline-string XLSX export without openpyxl's temporary worksheet files."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from io import BytesIO
from itertools import chain
from xml.etree.ElementTree import Element, SubElement, tostring
from zipfile import ZIP_DEFLATED, ZipFile

from app.agreements import AgreementGroup, CLINIC_NAME, HEADERS


NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
DISCUSSION_HEADERS = (*HEADERS, "Under Treatment", "Deactivate", "Other", "Call Center")


def _xml(root):
    return tostring(root, encoding="utf-8", xml_declaration=True)


def export_agreements(run) -> tuple[bytes, str]:
    label = f"Agreements {run.start_date:%Y-%m-%d}"
    rows = [["WhatsApp Number(with country code)", "First Name", "Last Name", f"Massege {label}"]]
    for item in run.ready:
        doctor = item.doctor
        rows.append([doctor.phone if doctor else "", doctor.first_name if doctor else CLINIC_NAME,
                     doctor.last_name if doctor else "", item.message])
    return _workbook(rows, (40, 20, 20, 60)), f"WAPlusSenderTemplate {label}.xlsx"


def export_doctor_agreements(group: AgreementGroup, report_date: date) -> tuple[bytes, str]:
    rows = ((row.file_number, row.patient_name, row.doctor, row.remained, "", "", "", "")
            for row in group.rows)
    content = _workbook(chain([DISCUSSION_HEADERS], rows), (18, 32, 32, 20, 24, 24, 40, 24), filter_rows=True)
    # Keep Unicode names, but remove path separators and Windows filename characters.
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", group.display_name)[:90].strip(" .") or "Doctor"
    return content, f"Agreements {report_date:%Y-%m-%d} - {name}.xlsx"


def export_all_doctor_agreements(groups: list[AgreementGroup], report_date: date) -> tuple[bytes, str]:
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for index, group in enumerate(groups, 1):
            content, filename = export_doctor_agreements(group, report_date)
            # A numeric prefix also disambiguates names that sanitize to the same filename.
            archive.writestr(f"{index:03d} {filename}", content)
    return output.getvalue(), f"Agreement doctor sheets {report_date:%Y-%m-%d}.zip"


def _workbook(rows, widths, *, filter_rows=False) -> bytes:
    sheet = Element("worksheet", xmlns=NS)
    views = SubElement(sheet, "sheetViews")
    view = SubElement(views, "sheetView", workbookViewId="0")
    SubElement(view, "pane", ySplit="1", topLeftCell="A2", activePane="bottomLeft", state="frozen")
    columns = SubElement(sheet, "cols")
    for index, width in enumerate(widths, 1):
        SubElement(columns, "col", min=str(index), max=str(index), width=str(width), customWidth="1")
    data = SubElement(sheet, "sheetData")
    for index, values in enumerate(rows, 1):
        row = SubElement(data, "row", r=str(index))
        if index == 1:
            row.set("ht", "30")
            row.set("customHeight", "1")
        for column, value in enumerate(values):
            numeric = isinstance(value, Decimal)
            style = "1" if index == 1 else ("4" if numeric else ("3" if filter_rows or column == 3 else "2"))
            cell = SubElement(row, "c", r=f"{'ABCDEFGH'[column]}{index}", t="n" if numeric else "inlineStr", s=style)
            if numeric:
                SubElement(cell, "v").text = str(value)
                continue
            text = SubElement(SubElement(cell, "is"), "t", {"{http://www.w3.org/XML/1998/namespace}space": "preserve"})
            # Text stays literal even when a name, identifier, or message begins with '='.
            text.text = str(value or "")
    if filter_rows:
        SubElement(sheet, "autoFilter", ref=f"A1:H{index}")
    workbook = Element("workbook", {"xmlns": NS, "xmlns:r": REL})
    SubElement(SubElement(workbook, "sheets"), "sheet", name="Sheet1", sheetId="1", attrib={"r:id": "rId1"})
    types = Element("Types", xmlns="http://schemas.openxmlformats.org/package/2006/content-types")
    for extension, content_type in (("rels", "application/vnd.openxmlformats-package.relationships+xml"), ("xml", "application/xml")):
        SubElement(types, "Default", Extension=extension, ContentType=content_type)
    for part, kind in (("workbook", "sheet.main"), ("worksheets/sheet1", "worksheet"), ("styles", "styles")):
        SubElement(types, "Override", PartName=f"/xl/{part}.xml", ContentType=f"application/vnd.openxmlformats-officedocument.spreadsheetml.{kind}+xml")
    root_rels = Element("Relationships", xmlns="http://schemas.openxmlformats.org/package/2006/relationships")
    SubElement(root_rels, "Relationship", Id="rId1", Type=REL + "/officeDocument", Target="xl/workbook.xml")
    workbook_rels = Element("Relationships", xmlns="http://schemas.openxmlformats.org/package/2006/relationships")
    for index, kind, target in ((1, "worksheet", "worksheets/sheet1.xml"), (2, "styles", "styles.xml")):
        SubElement(workbook_rels, "Relationship", Id=f"rId{index}", Type=REL + "/" + kind, Target=target)
    styles = f'''<styleSheet xmlns="{NS}">
      <fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/></font></fonts>
      <fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF17324D"/></patternFill></fill></fills>
      <borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
      <cellXfs count="5"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
      <xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>
      <xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0"/>
      <xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>
      <xf numFmtId="4" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment vertical="top"/></xf></cellXfs>
      <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>'''
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for path, root in (("[Content_Types].xml", types), ("_rels/.rels", root_rels),
                           ("xl/workbook.xml", workbook), ("xl/_rels/workbook.xml.rels", workbook_rels),
                           ("xl/worksheets/sheet1.xml", sheet)):
            archive.writestr(path, _xml(root))
        archive.writestr("xl/styles.xml", styles.encode("utf-8"))
    return output.getvalue()
