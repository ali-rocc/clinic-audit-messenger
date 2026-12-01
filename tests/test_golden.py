"""Message and export regression checks built entirely from synthetic inputs."""
import io

from openpyxl import load_workbook

from app.exporting import export_run
from app.messaging import generate_messages
from app.parsing import parse_workbook
from app.runs import ActiveRun
from tests.synthetic import PREPARED_FIXTURE


def test_synthetic_message_matches_expected_text(database):
    parsed = parse_workbook(PREPARED_FIXTURE.read_bytes())
    result = generate_messages(parsed, database)
    assert len(parsed.rows) == 24
    assert len(result.messages) == 24
    assert sum(item.status == "ready" for item in result.messages) == 20
    assert [item.doctor.salutation for item in result.messages if item.status == "missing_phone"] == [
        f"Dr. Demo {i}" for i in range(19, 23)
    ]
    assert result.messages[0].message == """*Weekly Random Sample Review*
Date: 2026/08/22 - 2026/08/27
Clinic: Example Clinic
Dear Dr. Demo 01,

A random sample of your patient files for this period was reviewed. Below are the findings.

✅ *Progress Note:* Progress notes were documented in all sampled files.
➖ *Consent Signature:* Not applicable for the sampled files this week.
❌ *Treatment Plan Signature:* Treatment plan signature is missing in the following files:
● File #DEMO-001 (2026/08/22)

Thank you for your cooperation and continuous commitment to documentation quality."""


def test_export_contract_preserves_columns_order_and_phone_text(database):
    parsed = parse_workbook(PREPARED_FIXTURE.read_bytes())
    result = generate_messages(parsed, database)
    run = ActiveRun("run", 1, 0, 99999999999, "synthetic.xlsx", parsed.sheet, parsed.start_date,
                    parsed.end_date, len(parsed.rows), result.messages)
    content, filename = export_run(run)
    sheet = load_workbook(io.BytesIO(content)).active
    assert filename == "WAPlusSenderTemplate 22-27.xlsx"
    assert sheet.max_row == 21 and sheet.max_column == 4
    assert [cell.value for cell in sheet[1]] == ["WhatsApp Number(with country code)", "First Name", "Last Name", "Massege 22-27"]
    assert [cell.value for cell in sheet[2]] == ["+12025550101", "Dr. Demo", "01", result.messages[0].message]
    assert sheet["A21"].value == "+12025550124"
    assert all(sheet.cell(row, 1).number_format == "@" for row in range(2, 22))
