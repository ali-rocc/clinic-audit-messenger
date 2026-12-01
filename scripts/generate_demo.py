"""Write three clearly synthetic workbooks into an ignored local directory."""
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook


def workbooks():
    raw = Workbook()
    ws = raw.active
    ws.title = "Synthetic Raw Report"
    ws.append(["Treated", "Clinic", "Exit", "Entry", "Calling", "Reception", "File", "Patient"])
    ws.append(["Demo Doctor", "", "", "", "", "", "Doctor name", ""])
    for i in range(1, 4):
        ws.append(["Yes", "Example Clinic", datetime(2026, 1, 5, 11, i),
                   datetime(2026, 1, 5, 10, i), datetime(2026, 1, 5, 9, i),
                   datetime(2026, 1, 5, 8, i), f"DEMO-{i:03d}", f"Synthetic Patient {i:03d}"])
    prepared = Workbook()
    prepared.active.title = "Synthetic Prepared Audit"
    prepared.active.append(["التاريخ", "الطبيب", "اسم المريض", "رقم الملف", "كتابة الملاحظات", "توقيع الاقرار", "توقيع الخطة العلاجية"])
    prepared.active.append([datetime(2026, 1, 5), "Demo Doctor", "Synthetic Patient 001", "DEMO-001", True, "N/A", False])
    agreements = Workbook()
    agreements.active.title = "Synthetic Agreements"
    agreements.active.append(["File No.", "Patient Name", "Doctor", "Remained"])
    agreements.active.append(["DEMO-001", "Synthetic Patient 001", "Demo Doctor", 125.00])
    return {"synthetic-raw.xlsx": raw, "synthetic-prepared.xlsx": prepared,
            "agreements_20260105.xlsx": agreements}


def main():
    destination = Path(__file__).resolve().parents[1] / "data" / "demo"
    destination.mkdir(parents=True, exist_ok=True)
    for name, workbook in workbooks().items():
        # Exclusive creation protects any existing local files.
        with (destination / name).open("xb") as handle:
            workbook.save(handle)
        print(f"Created data/demo/{name}")
    print("These workbooks contain fictional people and identifiers only.")


if __name__ == "__main__":
    main()
