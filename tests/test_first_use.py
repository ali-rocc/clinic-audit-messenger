"""Exercise a clean installation through the public HTTP interface."""
import io

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.config import get_settings
from app.main import create_app
from scripts.generate_demo import workbooks
from tests.test_web import csrf_from, login_and_change_password


@pytest.mark.empty_directory
def test_first_use_without_seeded_contacts(app_settings):
    app = create_app(app_settings)
    with TestClient(app) as client:
        assert app.state.db.one("SELECT COUNT(*) n FROM doctors")["n"] == 0
        template = app.state.db.one("SELECT * FROM message_templates")
        assert not template["clinical_enabled"] and not template["icd_enabled"]
        assert client.get("/health").json()["status"] == "ok"
        login_and_change_password(client)
        token = csrf_from(client.get("/admin/doctors/new"))
        created = client.post("/admin/doctors/new", data={
            "csrf_token": token, "canonical_ar": "Demo Doctor", "first_name": "Demo", "last_name": "Doctor",
            "salutation": "Dr. Demo", "phone": "+12025550100", "export_order": "1", "active": "on",
        }, follow_redirects=False)
        assert created.status_code == 303
        output = io.BytesIO()
        workbooks()["synthetic-raw.xlsx"].save(output)
        uploaded = client.post("/raw-audits", data={"csrf_token": token, "sampling_unit": "doctor_period", "sample_size": "1"},
                               files={"raw_file": ("synthetic-raw.xlsx", output.getvalue())}, follow_redirects=False)
        assert uploaded.status_code == 303
        draft_url = uploaded.headers["location"]
        page = client.get(draft_url)
        # Recover the selected row from the rendered page, as a browser would.
        import re
        sample_id = re.search(r'data-sample-id="([^"]+)"', page.text).group(1)
        headers = {"X-CSRF-Token": token}
        saved = client.put(f"{draft_url}/samples/{sample_id}", headers=headers,
                           json={"progress": "yes", "consent": "na", "plan": "no", "version": 1})
        assert saved.status_code == 200
        confirmed = client.put(f"{draft_url}/samples/{sample_id}/first-check", headers=headers,
                               json={"version": 2, "request_id": "synthetic-first-use"})
        assert confirmed.status_code == 200
        finalized = client.post(draft_url + "/finalize", data={"csrf_token": token}, follow_redirects=False)
        assert finalized.status_code == 303
        run_url = finalized.headers["location"]
        assert "Dr. Demo" in client.get(run_url).text
        assert client.post(run_url + "/export", data={"csrf_token": token}).status_code == 422
        reviewed = client.put(run_url + "/messages/1/review", headers=headers, json={"reviewed": True, "version": 1})
        assert reviewed.status_code == 200
        exported = client.post(run_url + "/export", data={"csrf_token": token})
        assert exported.status_code == 200
        sheet = load_workbook(io.BytesIO(exported.content)).active
        assert sheet.max_row == 2 and sheet.max_column == 4
        assert sheet["A2"].value == "+12025550100"
        assert "DEMO-" in sheet["D2"].value
        assert client.get(draft_url + "/workbook").status_code == 200


def test_startup_requires_explicit_private_configuration(monkeypatch):
    for name in ("APP_SECRET_KEY", "APP_DRAFT_ENCRYPTION_KEY", "APP_INITIAL_ADMIN_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError, match="APP_SECRET_KEY"):
        get_settings()
    monkeypatch.setenv("APP_SECRET_KEY", "s" * 48)
    monkeypatch.setenv("APP_DRAFT_ENCRYPTION_KEY", "s" * 48)
    monkeypatch.setenv("APP_INITIAL_ADMIN_PASSWORD", "SyntheticPassword123!")
    with pytest.raises(RuntimeError, match="must be different"):
        get_settings()
