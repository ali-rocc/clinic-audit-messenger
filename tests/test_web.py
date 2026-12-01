from __future__ import annotations

import re

from fastapi.testclient import TestClient

from app.main import create_app


from tests.synthetic import RAW_FIXTURE, PREPARED_FIXTURE


def csrf_from(response) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match
    return match.group(1)


def login_and_change_password(client: TestClient):
    page = client.get("/login")
    response = client.post(
        "/login",
        data={"csrf_token": csrf_from(page), "username": "admin", "password": "Temporary123!"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/change-password"
    page = client.get("/change-password")
    response = client.post(
        "/change-password",
        data={"csrf_token": csrf_from(page), "password": "NewPassword123!", "confirm": "NewPassword123!"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/"


def review_all_messages(client, app, location, token):
    run = app.state.runs.get(location.rsplit("/", 1)[-1], 1)
    for message in run.ready:
        response = client.put(
            f"{location}/messages/{message.doctor.id}/review",
            headers={"X-CSRF-Token": token},
            json={"reviewed": True, "version": message.version},
        )
        assert response.status_code == 200


def confirm_all_patients(client, app, draft_id, token):
    draft = app.state.raw_audits.get(draft_id, 1, True)
    for sample in draft.payload['samples']:
        if sample.get('first_check'):
            continue
        result = client.put(f'/raw-audits/{draft_id}/samples/{sample["id"]}/first-check',
                            headers={'X-CSRF-Token': token},
                            json={'version': draft.revision, 'request_id': 'confirm-' + sample['id']})
        assert result.status_code == 200, result.text
        draft = app.state.raw_audits.get(draft_id, 1, True)


def test_wrong_password_keeps_login_layout_intact(app_settings):
    app = create_app(app_settings)
    with TestClient(app) as client:
        page = client.get("/login")
        response = client.post(
            "/login",
            data={"csrf_token": csrf_from(page), "username": "admin", "password": "DefinitelyWrong123!"},
        )
        assert response.status_code == 200
        assert 'class="content auth-layout"' in response.text
        assert response.text.count('class="auth-art"') == 1
        assert response.text.count('class="auth-card"') == 1
        assert 'class="alert error login-error"' in response.text
        assert response.text.index('class="alert error login-error"') > response.text.index('class="auth-card"')


def test_stale_login_session_recovers_to_login_card(app_settings):
    app = create_app(app_settings)
    with TestClient(app) as client:
        response = client.post(
            "/login",
            data={"csrf_token": "stale-token", "username": "admin", "password": "Temporary123!"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/login?session=expired"
        recovered = client.get(response.headers["location"])
        assert recovered.status_code == 200
        assert "Your sign-in session expired" in recovered.text
        assert 'class="alert error login-error"' in recovered.text


def test_authenticated_upload_review_and_export(app_settings):
    app = create_app(app_settings)
    with TestClient(app) as client:
        assert client.get("/health").json()["status"] == "ok"
        login_and_change_password(client)
        page = client.get("/")
        with PREPARED_FIXTURE.open("rb") as workbook:
            response = client.post(
                "/runs",
                data={"csrf_token": csrf_from(page)},
                files={"audit_file": ("audit.xlsx", workbook, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                follow_redirects=False,
            )
        assert response.status_code == 303
        assert response.headers["location"].startswith("/runs/")
        review = client.get(response.headers["location"])
        assert "24" in review.text
        assert "Dr. Demo 01" in review.text
        assert "Dr. Demo 19" in review.text
        token = csrf_from(review)
        review_all_messages(client, app, response.headers["location"], token)
        exported = client.post(response.headers["location"] + "/export", data={"csrf_token": token})
        assert exported.status_code == 200
        assert len(exported.content) > 5_000
        assert "WAPlusSenderTemplate 22-27.xlsx" in exported.headers["content-disposition"]
        assert client.get(response.headers["location"]).status_code == 404


def test_admin_pages_and_arabic_direction(app_settings):
    app = create_app(app_settings)
    with TestClient(app) as client:
        login_and_change_password(client)
        page = client.get("/admin/doctors?lang=ar")
        assert page.status_code == 200
        assert '<html lang="ar" dir="rtl">' in page.text
        assert "دليل الأطباء" in page.text
        assert "د. طبيب تجريبي 01" in page.text
