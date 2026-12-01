"""Verified first checks and follow-up evidence, stored only in encrypted drafts."""
from __future__ import annotations

import copy
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from app.database import utcnow
from app.raw_audits import RawAuditError, payload_can_edit, payload_criteria, sample_answer, sample_is_complete


OUTCOMES = {"unknown", "no_reminder_recorded", "after_reminder"}
METRIC_FIELDS = ("first_yes", "first_no", "first_na", "recovered", "reminded_items",
                 "after_reminder", "reminder_events", "followup_unknown", "no_reminder_recorded")


def enabled(payload):
    return payload.get("first_check_version") == 1


def require_tracking(payload):
    if not enabled(payload):
        raise RawAuditError("This legacy audit does not support first-check tracking.")
    if not payload_can_edit(payload):
        raise RawAuditError("The correction window for this audit has closed.")


def find_sample(payload, sample_id):
    sample = next((s for s in payload["samples"] if s["id"] == sample_id), None)
    if sample is None:
        raise RawAuditError("Sampled patient was not found.")
    return sample


def operation_replayed(payload, request_id, action, user_id, values):
    require_tracking(payload)
    if not request_id or not 8 <= len(request_id) <= 100:
        raise RawAuditError("A request identifier of 8–100 characters is required.")
    signature = json.dumps([action, user_id, values], sort_keys=True, ensure_ascii=False)
    existing = payload.get("first_check_operations", {}).get(request_id)
    if existing is not None and existing != signature:
        raise RawAuditError("This request identifier was already used for another action.")
    return existing is not None, signature


def confirm_first_check(payload, sample_id, user_id):
    require_tracking(payload)
    sample = find_sample(payload, sample_id)
    _confirm_sample(payload, sample, user_id)


def _confirm_sample(payload, sample, user_id, *, automatic=False):
    if sample.get("first_check"):
        raise RawAuditError("This patient's first check is already confirmed.")
    if not sample_is_complete(sample, payload_criteria(payload)):
        raise RawAuditError("Complete every checklist item before confirming the first check.")
    answers = {c["id"]: sample_answer(sample, c["id"]) for c in payload_criteria(payload)}
    sample["first_check"] = {"answers": answers, "original_answers": dict(answers),
                             "confirmed_at": utcnow(), "confirmed_by": user_id, "amendments": [],
                             "confirmation_method": "automatic" if automatic else "manual"}
    sample["followups"] = {}


def auto_confirmation_enabled(payload):
    return enabled(payload) and payload.get("auto_confirm_first_check") is True


def auto_confirm_sample(payload, sample, user_id):
    if (not auto_confirmation_enabled(payload) or payload.get("status") != "in_progress"
            or sample.get("first_check") or not sample_is_complete(sample, payload_criteria(payload))):
        return
    require_tracking(payload)
    if user_id is None:
        raise RawAuditError("An authenticated user is required for automatic first-check confirmation.")
    _confirm_sample(payload, sample, user_id, automatic=True)


def set_auto_confirmation(payload, value, user_id):
    require_tracking(payload)
    if payload.get("status") != "in_progress":
        raise RawAuditError("Automatic first-check confirmation can only be changed before finalization.")
    payload["auto_confirm_first_check"] = value
    for sample in payload["samples"]:
        auto_confirm_sample(payload, sample, user_id)


def matching_reminders(payload, sample_id, criterion_id):
    return [r for r in payload.get("reminders", []) if
            {"sample_id": sample_id, "criterion_id": criterion_id} in r["targets"]]


def log_reminder(payload, targets, sent_at, user_id):
    require_tracking(payload)
    try:
        sent = datetime.fromisoformat(sent_at)
        if sent.tzinfo is None or sent > datetime.now(timezone.utc):
            raise ValueError()
    except (TypeError, ValueError):
        raise RawAuditError("Enter the actual reminder time, including timezone; it cannot be in the future.")
    unique = {(t["sample_id"], t["criterion_id"]) for t in targets}
    if not unique or len(unique) != len(targets):
        raise RawAuditError("Select distinct missing checklist items for this reminder.")
    for sample_id, criterion_id in unique:
        sample = find_sample(payload, sample_id)
        first = sample.get("first_check")
        if not first or first["answers"].get(criterion_id) != "no":
            raise RawAuditError("Reminders must target confirmed, initially missing items.")
        if sent < datetime.fromisoformat(first["confirmed_at"]):
            raise RawAuditError("A reminder cannot precede the confirmed first check.")
        followup = sample.get("followups", {}).get(criterion_id)
        if sample_answer(sample, criterion_id) != "no" and not (
            sample_answer(sample, criterion_id) == "yes" and followup and
            sent <= datetime.fromisoformat(followup["verified_at"])
        ):
            raise RawAuditError("The reminder must concern a missing item or precede its verified completion.")
    record = {"id": uuid.uuid4().hex, "targets": copy.deepcopy(targets),
              "sent_at": sent.astimezone(timezone.utc).isoformat(), "recorded_at": utcnow(), "recorded_by": user_id}
    payload.setdefault("reminders", []).append(record)
    # Evidence recorded later can invalidate a previous 'no reminder recorded' classification.
    for sample_id, criterion_id in unique:
        sample = find_sample(payload, sample_id)
        followup = sample.get("followups", {}).get(criterion_id)
        if followup and followup["outcome"] == "no_reminder_recorded":
            sample.setdefault("followup_history", []).append({"criterion_id": criterion_id, **copy.deepcopy(followup)})
            followup.update(outcome="unknown", reminder_id=None, classified_at=utcnow(), classified_by=user_id)
    return record


def set_followup(payload, sample, criterion_id, evidence, user_id):
    first = sample.get("first_check")
    applicable = first and first["answers"].get(criterion_id) == "no" and sample_answer(sample, criterion_id) == "yes"
    old = sample.get("followups", {}).get(criterion_id)
    if not applicable:
        if evidence:
            raise RawAuditError("Follow-up evidence requires an initially missing item that is now complete.")
        if old:
            sample.setdefault("followup_history", []).append({"criterion_id": criterion_id, **copy.deepcopy(old)})
            del sample["followups"][criterion_id]
        return
    if evidence is None and old:
        return
    evidence = evidence or {"outcome": "unknown"}
    outcome = evidence.get("outcome", "unknown")
    if outcome not in OUTCOMES:
        raise RawAuditError("Invalid follow-up outcome.")
    reminders = matching_reminders(payload, sample["id"], criterion_id)
    if outcome == "no_reminder_recorded" and reminders:
        raise RawAuditError("A reminder is recorded for this item; choose a verified outcome or Unknown.")
    reminder_id = evidence.get("reminder_id")
    if outcome == "after_reminder":
        if not evidence.get("verified") or not any(r["id"] == reminder_id for r in reminders):
            raise RawAuditError("Explicit verification and a linked reminder are required.")
    elif reminder_id:
        raise RawAuditError("Only a verified after-reminder outcome can link a reminder.")
    if old:
        sample.setdefault("followup_history", []).append({"criterion_id": criterion_id, **copy.deepcopy(old)})
    sample.setdefault("followups", {})[criterion_id] = {
        "outcome": outcome, "reminder_id": reminder_id, "verified_at": old["verified_at"] if old else utcnow(),
        "classified_at": utcnow(), "classified_by": user_id,
    }


def amend_first_check(payload, sample_id, values, reason, user_id):
    require_tracking(payload)
    sample = find_sample(payload, sample_id)
    first = sample.get("first_check")
    reason = reason.strip()
    if not first or not 3 <= len(reason) <= 500:
        raise RawAuditError("A confirmed first check and a reason of 3–500 characters are required.")
    if not values or any(k not in first["answers"] or v not in {"yes", "no", "na"} for k, v in values.items()):
        raise RawAuditError("Choose valid first-check answers.")
    changes = {key: {"previous": first["answers"][key], "value": value}
               for key, value in values.items() if first["answers"][key] != value}
    if not changes:
        return
    first["amendments"].append({"changes": changes, "reason": reason, "user_id": user_id, "at": utcnow()})
    first["answers"].update(values)
    for key in changes:
        set_followup(payload, sample, key, None, user_id)


def summary(payload):
    return {"enabled": enabled(payload), "confirmed": sum(bool(s.get("first_check")) for s in payload["samples"]),
            "auto_confirm": auto_confirmation_enabled(payload),
            "total": len(payload["samples"]),
            "samples": {s["id"]: {"first_check": s.get("first_check"), "followups": s.get("followups", {})}
                        for s in payload["samples"]}, "reminders": payload.get("reminders", [])}


def metric_counts(payload):
    counts: dict[tuple[int, str], dict[str, Any]] = {}
    reminder_ids: dict[tuple[int, str], set[str]] = {}
    if not enabled(payload):
        return counts
    for sample in payload["samples"]:
        if not sample.get("doctor_id") or not sample.get("first_check"):
            continue
        for criterion in payload_criteria(payload):
            key = criterion["id"]
            metric_key = (int(sample["doctor_id"]), key)
            item = counts.setdefault(metric_key, {k: 0 for k in METRIC_FIELDS})
            first = sample["first_check"]["answers"][key]
            item["first_" + first] += 1
            if first != "no":
                continue
            reminders = matching_reminders(payload, sample["id"], key)
            item["reminded_items"] += bool(reminders)
            reminder_ids.setdefault(metric_key, set()).update(r["id"] for r in reminders)
            item["reminder_events"] = len(reminder_ids[metric_key])
            if sample_answer(sample, key) == "yes":
                item["recovered"] += 1
                outcome = sample.get("followups", {}).get(key, {}).get("outcome", "unknown")
                item[{"unknown": "followup_unknown", "no_reminder_recorded": "no_reminder_recorded",
                      "after_reminder": "after_reminder"}[outcome]] += 1
    return counts
