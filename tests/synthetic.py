"""Generated fictional fixtures. No source reports or real contacts are used."""
import io
from datetime import datetime
from functools import lru_cache

from openpyxl import Workbook
import xlwt

from app.database import utcnow
from app.directory import normalize_doctor_name, normalize_phone


def seed_doctors(database):
    if database.one("SELECT COUNT(*) n FROM doctors")["n"]:
        return
    now = utcnow()
    for i in range(1, 25):
        canonical = f"د. طبيب تجريبي {i:02d}"
        # Fictional NANP 555-01xx numbers; these are never sent to a service.
        phone = None if 19 <= i <= 22 else f"+120255501{i:02d}"
        doctor_id = database.execute(
            "INSERT INTO doctors(canonical_ar,first_name,last_name,salutation,phone,phone_key,export_order,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (canonical, "Dr. Demo", f"{i:02d}", f"Dr. Demo {i:02d}", phone, normalize_phone(phone), i, now, now),
        )
        database.execute("INSERT INTO doctor_aliases(doctor_id,alias,normalized_alias) VALUES(?,?,?)",
                         (doctor_id, canonical, normalize_doctor_name(canonical)))


@lru_cache
def raw_bytes():
    workbook = xlwt.Workbook()
    sheet = workbook.add_sheet("Sheet")
    rows = [["Treated", "Clinic", "Exit", "Entry", "Calling", "Reception", "File", "Patient"]]
    for doctor in range(1, 25):
        rows.append([f"د. طبيب تجريبي {doctor:02d}", "", "", "", "", "", "Doctor name - إسم الطبيب", ""])
        for day in (5, 10):
            for patient in range(3):
                row = ["لا" if patient == 0 else "نعم", "Example Clinic",
                       datetime(2026, 9, day, 11, patient), datetime(2026, 9, day, 10, patient),
                       datetime(2026, 9, day, 9, patient), datetime(2026, 9, day, 8, patient),
                       f"DEMO-{doctor:02d}-{day}-{patient}", f"Synthetic Patient {doctor:02d}-{day}-{patient}"]
                rows.append(row)
                if doctor <= 8 and day == 5 and patient == 0:
                    rows.append(row.copy())
    style = xlwt.easyxf(num_format_str="yyyy-mm-dd hh:mm")
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            sheet.write(r, c, value, style if isinstance(value, datetime) else xlwt.Style.default_style)
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


@lru_cache
def prepared_bytes():
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Synthetic Audit"
    sheet.append(["التاريخ", "الطبيب", "اسم المريض", "رقم الملف", "كتابة الملاحظات", "توقيع الاقرار", "توقيع الخطة العلاجية"])
    for i in range(1, 25):
        sheet.append([datetime(2026, 8, 22 if i == 1 else 27), f"د. طبيب تجريبي {i:02d}",
                      f"Synthetic Patient {i:02d}", f"DEMO-{i:03d}", True, "N/A", False])
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


class MemoryWorkbook:
    def __init__(self, name, generate):
        self.name = name
        self.generate = generate

    def read_bytes(self):
        return self.generate()

    def open(self, mode="rb"):
        assert mode == "rb"
        return io.BytesIO(self.read_bytes())


RAW_FIXTURE = MemoryWorkbook("synthetic-raw.xls", raw_bytes)
PREPARED_FIXTURE = MemoryWorkbook("synthetic-audit.xlsx", prepared_bytes)
