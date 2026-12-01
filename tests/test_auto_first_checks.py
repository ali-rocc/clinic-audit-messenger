from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

import pytest

from app import first_checks
from app.database import utcnow
from app.main import create_app
from app.raw_audits import RawAuditError, bulk_update_samples, replace_sample, update_sample
from tests.test_first_checks import tracked_payload
from tests.test_progress_tracker import add_draft, session


def auto_endpoint(draft):
    return f"/raw-audits/{draft.id}/first-check/auto-confirm"


def auto_body(draft, enabled=True, request_id="enable-auto-first"):
    return {"version": draft.revision, "enabled": enabled, "request_id": request_id}


def test_auto_confirmation_waits_for_complete_row_and_preserves_first_answers():
    payload = tracked_payload({1: ["no"]})
    payload["criteria"].append({"id": "extra", "label_en": "Extra", "label_ar": "Extra", "position": 2})
    first_checks.set_auto_confirmation(payload, True, 7)
    sample = payload["samples"][0]
    assert not sample.get("first_check")
    update_sample(payload, sample["id"], {"extra": "na"}, user_id=7)
    original = copy.deepcopy(sample["first_check"])
    assert original["answers"] == original["original_answers"] == {"custom": "no", "extra": "na"}
    assert original["confirmed_by"] == 7 and original["confirmation_method"] == "automatic"
    datetime.fromisoformat(original["confirmed_at"])
    update_sample(payload, sample["id"], {"custom": "yes"}, user_id=7)
    assert sample["first_check"] == original
    assert sample["followups"]["custom"]["outcome"] == "unknown"
    first_checks.set_auto_confirmation(payload, False, 7)
    assert sample["first_check"] == original
    with pytest.raises(RawAuditError, match="cannot be cleared"):
        update_sample(payload, sample["id"], {"extra": None}, user_id=7)


def test_bulk_auto_confirmation_uses_final_batch_answers_and_is_atomic():
    payload = tracked_payload({1: ["no", "yes"]})
    payload["criteria"].append({"id": "extra", "label_en": "Extra", "label_ar": "Extra", "position": 2})
    first_checks.set_auto_confirmation(payload, True, 1)
    first, second = payload["samples"]
    bulk_update_samples(payload, [
        {"sample_id": first["id"], "criterion_id": "extra", "value": "na"},
        {"sample_id": first["id"], "criterion_id": "custom", "value": "yes"},
    ], 1)
    assert first["first_check"]["answers"] == {"custom": "yes", "extra": "na"}
    # A row that is briefly complete during a batch must not lock before the batch ends.
    bulk_update_samples(payload, [
        {"sample_id": second["id"], "criterion_id": "extra", "value": "no"},
        {"sample_id": second["id"], "criterion_id": "custom", "value": None},
    ], 1)
    assert not second.get("first_check")
    before = copy.deepcopy(payload)
    with pytest.raises(RawAuditError):
        bulk_update_samples(payload, [
            {"sample_id": second["id"], "criterion_id": "custom", "value": "yes"},
            {"sample_id": first["id"], "criterion_id": "extra", "value": None},
        ], 1)
    assert payload == before


def test_auto_requires_an_identified_user_and_defaults_off():
    payload = tracked_payload({1: [None]})
    update_sample(payload, "1-0", {"custom": "yes"}, user_id=1)
    assert not payload["samples"][0].get("first_check")
    assert not first_checks.summary(payload)["auto_confirm"]
    payload["auto_confirm_first_check"] = True
    before = copy.deepcopy(payload)
    with pytest.raises(RawAuditError, match="authenticated user"):
        update_sample(payload, "1-0", {"custom": "no"})
    assert payload == before


def test_toggle_confirms_existing_complete_rows_and_persists_on_restart(session, app_settings):
    app, client, token = session
    draft = add_draft(app, complete=True)
    headers = {"X-CSRF-Token": token}
    endpoint = auto_endpoint(draft)
    body = auto_body(draft)
    assert client.put(endpoint, json=body).status_code == 403
    response = client.put(endpoint, headers=headers, json=body)
    assert response.status_code == 200
    assert response.json()["first_checks"]["auto_confirm"] is True
    assert response.json()["first_checks"]["confirmed"] == draft.selected_count
    updated = app.state.raw_audits.get(draft.id, 1, True)
    assert all(sample["first_check"]["confirmed_by"] == 1 for sample in updated.payload["samples"])
    assert all(sample["first_check"]["confirmation_method"] == "automatic" for sample in updated.payload["samples"])
    assert client.put(endpoint, headers=headers, json=body).json()["version"] == updated.revision
    reused = {**body, "enabled": False}
    assert client.put(endpoint, headers=headers, json=reused).status_code == 422
    stale = {**reused, "request_id": "disable-stale-auto"}
    assert client.put(endpoint, headers=headers, json=stale).status_code == 409
    assert app.state.raw_audits.get(draft.id, 1, True).payload["auto_confirm_first_check"] is True
    restarted = create_app(app_settings).state.raw_audits.get(draft.id, 1, True)
    assert restarted.payload["auto_confirm_first_check"] is True
    assert restarted.payload["samples"][0]["first_check"] == updated.payload["samples"][0]["first_check"]
    for language, label in (("en", "Auto-confirm first check"), ("ar", "تأكيد الفحص الأول تلقائياً")):
        page = client.get(f"/raw-audits/{draft.id}?lang={language}")
        assert label in page.text
        assert 'id="auto-confirm-first-check" type="checkbox" checked' in page.text
    off = client.put(endpoint, headers=headers, json=auto_body(updated, False, "disable-auto-first"))
    assert off.status_code == 200 and off.json()["first_checks"]["auto_confirm"] is False
    assert off.json()["first_checks"]["confirmed"] == draft.selected_count


def test_single_and_bulk_saves_auto_confirm_and_keep_performance_baseline(session):
    app, client, token = session
    draft = add_draft(app)
    headers = {"X-CSRF-Token": token}
    result = client.put(auto_endpoint(draft), headers=headers, json=auto_body(draft))
    assert result.status_code == 200 and result.json()["first_checks"]["confirmed"] == 0
    version = result.json()["version"]
    sample_id = draft.payload["samples"][0]["id"]
    endpoint = f"/raw-audits/{draft.id}/samples/{sample_id}"
    for index, (criterion, value) in enumerate((("progress", "yes"), ("consent", "na"), ("plan", "no"))):
        result = client.put(endpoint, headers=headers, json={"version": version, "answers": {criterion: value}})
        assert result.status_code == 200
        version = result.json()["version"]
        assert result.json()["first_checks"]["confirmed"] == (1 if index == 2 else 0)
    original = result.json()["first_checks"]["samples"][sample_id]["first_check"]
    updates = [{"sample_id": sample["id"], "criterion_id": criterion, "value": value}
               for sample in draft.payload["samples"][1:]
               for criterion, value in (("progress", "yes"), ("consent", "na"), ("plan", "no"))]
    result = client.put(f"/raw-audits/{draft.id}/answers", headers=headers,
                        json={"version": version, "updates": updates})
    assert result.status_code == 200
    assert result.json()["first_checks"]["confirmed"] == draft.selected_count
    result = client.put(endpoint, headers=headers, json={"version": result.json()["version"], "answers": {"plan": "yes"}})
    assert result.status_code == 200
    assert result.json()["first_checks"]["samples"][sample_id]["first_check"] == original
    finalized = client.post(f"/raw-audits/{draft.id}/finalize", data={"csrf_token": token}, follow_redirects=False)
    assert finalized.status_code == 303
    assert app.state.performance.readiness_score(draft.id)["readiness"] == 50
    assert app.state.performance.audit_score(draft.id)["current"] > 50
    finalized_draft = app.state.raw_audits.get(draft.id, 1, True)
    corrections = client.put(endpoint, headers=headers, json={"version": finalized_draft.revision, "answers": {"plan": "no"}})
    assert corrections.status_code == 200
    assert corrections.json()["readiness"]["readiness"] == 50
    assert corrections.json()["first_checks"]["samples"][sample_id]["first_check"] == original


def test_replacement_keeps_auto_mode_and_needs_its_own_first_results(session):
    app, client, token = session
    draft = add_draft(app, complete=True)
    first_checks.set_auto_confirmation(draft.payload, True, 1)
    sample = next(item for item in draft.payload["samples"] if draft.payload["reserves"][item["group_key"]])
    original = copy.deepcopy(sample["first_check"])
    replacement = replace_sample(draft.payload, sample["id"], "Chart unavailable")
    assert first_checks.summary(draft.payload)["auto_confirm"] is True
    assert not replacement.get("first_check")
    assert replacement["replacements"][-1]["first_check"] == original
    update_sample(draft.payload, replacement["id"], {"progress": "no", "consent": "na", "plan": "yes"}, user_id=1)
    assert replacement["first_check"]["answers"] == {"progress": "no", "consent": "na", "plan": "yes"}


def test_auto_mode_is_unavailable_for_legacy_finalized_expired_and_other_owners(session):
    app, client, token = session
    headers = {"X-CSRF-Token": token}
    legacy = add_draft(app, complete=True)
    legacy.payload.pop("first_check_version")
    legacy = app.state.raw_audits.save(legacy)
    assert client.put(auto_endpoint(legacy), headers=headers, json=auto_body(legacy)).status_code == 422
    assert 'id="auto-confirm-first-check"' not in client.get(f"/raw-audits/{legacy.id}").text
    draft = add_draft(app, complete=True)
    enabled = client.put(auto_endpoint(draft), headers=headers, json=auto_body(draft))
    assert enabled.status_code == 200
    assert client.post(f"/raw-audits/{draft.id}/finalize", data={"csrf_token": token}, follow_redirects=False).status_code == 303
    draft = app.state.raw_audits.get(draft.id, 1, True)
    assert client.put(auto_endpoint(draft), headers=headers, json=auto_body(draft, False, "finalized-auto-off")).status_code == 422
    assert 'id="auto-confirm-first-check"' not in client.get(f"/raw-audits/{draft.id}").text
    expired = add_draft(app)
    app.state.db.execute("UPDATE audit_drafts SET expires_at=? WHERE id=?",
                         ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), expired.id))
    assert client.put(auto_endpoint(expired), headers=headers, json=auto_body(expired)).status_code == 404
    owned = add_draft(app)
    other_user_id = app.state.db.execute(
        "INSERT INTO users(username,display_name,password_hash,role,created_at,updated_at) "
        "SELECT 'other','Other',password_hash,'operator',created_at,updated_at FROM users WHERE id=1"
    )
    other = app.state.raw_audits.create(other_user_id, copy.deepcopy(owned.payload))
    app.state.db.execute("UPDATE users SET role='operator',updated_at=? WHERE id=1", (utcnow(),))
    assert client.put(auto_endpoint(owned), headers=headers, json=auto_body(owned)).status_code == 200
    assert client.put(auto_endpoint(other), headers=headers, json=auto_body(other)).status_code == 404


def test_stale_answer_save_does_not_persist_auto_confirmation(session):
    app, client, token = session
    headers = {"X-CSRF-Token": token}
    draft = add_draft(app)
    response = client.put(auto_endpoint(draft), headers=headers, json=auto_body(draft))
    assert response.status_code == 200
    sample_id = draft.payload["samples"][0]["id"]
    stale = client.put(f"/raw-audits/{draft.id}/samples/{sample_id}", headers=headers,
                       json={"version": draft.revision, "answers": {"progress": "yes", "consent": "na", "plan": "no"}})
    assert stale.status_code == 409
    saved = app.state.raw_audits.get(draft.id, 1, True)
    assert not saved.payload["samples"][0].get("first_check")
    assert saved.completed_count == 0
