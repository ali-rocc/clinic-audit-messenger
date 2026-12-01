from __future__ import annotations

import sqlite3
import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import quote, unquote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware

from app.config import Settings, get_settings
from app.audit_workbook import generate_detailed_workbook
from app.database import Database, utcnow
from app.criteria import AuditCriteria, CriterionError
from app.directory import DoctorDirectory, normalize_doctor_name, normalize_phone
from app.exporting import export_run
from app.agreements import default_report_date, discover_agreement_sheets, parse_agreements, generate_agreement_messages, group_agreements
from app.agreement_export import export_doctor_agreements, export_all_doctor_agreements
from app.i18n import translations
from app.messaging import generate_messages, period_label
from app.parsing import MultipleSheetsError, WorkbookError, discover_audit_sheets, parse_workbook
from app.performance import PerformanceRepository
from app.performance_export import export_performance
from app import first_checks
from app.raw_audits import (
    DraftDecryptionError,
    DraftConflictError,
    RawAuditError,
    RawAuditRepository,
    completed_count,
    bulk_update_samples,
    create_payload,
    grouped_samples,
    progress_summary,
    payload_to_parsed_audit,
    sample_answer,
    sample_is_complete,
    replace_sample,
    update_sample,
)
from app.raw_parsing import MultipleRawSheetsError, parse_raw_workbook
from app.runs import ActiveRun, PendingRawRun, PendingRun, PendingAgreementRun, RunStore
from app.security import (
    clear_login_failures,
    csrf_token,
    hash_password,
    login_is_limited,
    record_login_failure,
    require_csrf,
    validate_password,
    verify_password,
)


BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _language(request: Request) -> str:
    requested = request.query_params.get("lang")
    if requested in {"en", "ar"}:
        request.session["lang"] = requested
    return request.session.get("lang", "en")


def _current_user(request: Request):
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    user = request.app.state.db.one("SELECT * FROM users WHERE id=? AND active=1", (user_id,))
    if not user:
        request.session.clear()
    return user


def _flash(request: Request, message: str, kind: str = "success") -> None:
    request.session["flash"] = {"message": message, "kind": kind}


def _render(request: Request, name: str, status_code: int = 200, **context) -> HTMLResponse:
    lang = _language(request)
    user = _current_user(request)
    data = {
        "request": request,
        "lang": lang,
        "dir": "rtl" if lang == "ar" else "ltr",
        "tr": translations(lang),
        "user": user,
        "csrf_token": csrf_token(request),
        "flash": request.session.pop("flash", None),
        "format_riyadh": lambda value: datetime.fromisoformat(value).astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M"),
        "progress_summary": progress_summary,
        "first_check_summary": first_checks.summary,
        **context,
    }
    return templates.TemplateResponse(request, name, data, status_code=status_code)


def _redirect_login() -> RedirectResponse:
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)


def _require_admin(request: Request):
    user = _current_user(request)
    if not user:
        return None, _redirect_login()
    if user["must_change_password"]:
        return None, RedirectResponse("/change-password", status_code=303)
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user, None


def _make_active(
    request: Request, filename: str, parsed, run_id: str | None = None,
    raw_audit_id: str | None = None,
) -> ActiveRun:
    generated = generate_messages(parsed, request.app.state.db)
    return request.app.state.runs.add_active(
        request.session["user_id"], filename, parsed.sheet, parsed.start_date, parsed.end_date,
        len(parsed.rows), generated.messages, generated.warnings, run_id, raw_audit_id,
    )


def _raw_draft(request: Request, draft_id: str, user):
    try:
        return request.app.state.raw_audits.get(draft_id, user["id"], user["role"] == "admin")
    except DraftDecryptionError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _download_headers(filename: str, fallback: str) -> dict[str, str]:
    return {"Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"}


def _doctor_form_values(form) -> dict:
    values = dict(form)
    values["aliases"] = [line.strip() for line in str(form.get("aliases", "")).splitlines() if line.strip()]
    values["active"] = bool(form.get("active"))
    return values


class MessageUpdate(BaseModel):
    message: str
    version: int | None = None


class MessageReviewUpdate(BaseModel):
    reviewed: bool
    version: int


class FollowupEvidence(BaseModel):
    outcome: Literal["unknown", "no_reminder_recorded", "after_reminder"]
    reminder_id: str | None = None
    verified: bool = False


class SampleUpdate(BaseModel):
    answers: dict[str, Literal["yes", "no", "na"] | None] | None = None
    version: int | None = None
    progress: Literal["yes", "no", "na"] | None = None
    consent: Literal["yes", "no", "na"] | None = None
    plan: Literal["yes", "no", "na"] | None = None
    followups: dict[str, FollowupEvidence] | None = None


class CellUpdate(BaseModel):
    sample_id: str
    criterion_id: str
    value: Literal["yes", "no", "na"] | None
    followup: FollowupEvidence | None = None


class BulkAnswerUpdate(BaseModel):
    version: int
    updates: list[CellUpdate]


class FirstCheckConfirm(BaseModel):
    version: int
    request_id: str = Field(min_length=8, max_length=100)


class AutoFirstCheckConfirm(FirstCheckConfirm):
    enabled: bool


class ReminderTarget(BaseModel):
    sample_id: str
    criterion_id: str


class ReminderRecord(FirstCheckConfirm):
    targets: list[ReminderTarget] = Field(min_length=1)
    sent_at: str


class FirstCheckAmend(BaseModel):
    version: int
    answers: dict[str, Literal["yes", "no", "na"]]
    reason: str = Field(min_length=3, max_length=500)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    @asynccontextmanager
    async def lifespan(application):
        async def expire_runs():
            while True:
                application.state.runs.cleanup()
                await asyncio.sleep(min(30, max(0.1, settings.run_ttl_seconds)))
        task = asyncio.create_task(expire_runs())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="Audit Messenger", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie="audit_session",
        max_age=settings.run_ttl_seconds,
        same_site="lax",
        https_only=settings.cookie_secure,
    )
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
    app.state.settings = settings
    app.state.db = Database(settings.database_path)
    app.state.db.initialize(settings.initial_admin_password)
    app.state.criteria = AuditCriteria(app.state.db)
    app.state.runs = RunStore(settings.run_ttl_seconds)
    app.state.raw_audits = RawAuditRepository(
        app.state.db, settings.encryption_key_bytes(), settings.raw_draft_ttl_seconds,
    )
    app.state.performance = PerformanceRepository(app.state.db)
    # Backfill still-retained finalized drafts created before performance reporting existed.
    try:
        retained_drafts = app.state.raw_audits.list(0, True)
    except DraftDecryptionError:
        retained_drafts = []
    for existing in retained_drafts:
        if existing.status != "finalized" or app.state.db.one(
            "SELECT audit_id FROM performance_audits WHERE audit_id=?", (existing.id,),
        ):
            continue
        finalized_at = existing.finalized_at or existing.updated_at
        deadline = existing.correction_deadline or (
            datetime.fromisoformat(finalized_at) + timedelta(days=14)
        ).isoformat()
        directory = DoctorDirectory(app.state.db)
        for sample in existing.payload.get("samples", []):
            doctor = directory.match(sample["candidate"]["doctor"])
            sample["doctor_id"] = doctor.id if doctor else None
            sample.setdefault("baseline_answers", {
                criterion["id"]: sample_answer(sample, criterion["id"])
                for criterion in existing.payload["criteria"]
            })
        existing.payload["finalized_at"] = finalized_at
        existing.payload["correction_deadline"] = deadline
        app.state.raw_audits.save(
            existing, after_save=lambda db, payload, item=existing: app.state.performance.finalize(
                item.id, item.owner_user_id, payload, connection=db,
            ),
        )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        if not request.url.path.startswith("/static/"):
            request.app.state.raw_audits.cleanup()
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; frame-ancestors 'none'; form-action 'self'; base-uri 'self'"
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        else:
            response.headers["Cache-Control"] = "no-store"
        if request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    @app.get("/health")
    def health():
        return {"status": "ok", "version": "3.1.1"}

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        user = _current_user(request)
        if not user:
            return _redirect_login()
        if user["must_change_password"]:
            return RedirectResponse("/change-password", status_code=303)
        try:
            drafts = request.app.state.raw_audits.list(user["id"], user["role"] == "admin")
        except DraftDecryptionError:
            drafts = []
        history = request.app.state.performance.closed_history(user["id"], user["role"] == "admin")
        return _render(request, "upload.html", drafts=drafts, history=history)

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        if _current_user(request):
            return RedirectResponse("/", status_code=303)
        error = "Your sign-in session expired. Please try again." if request.query_params.get("session") == "expired" else None
        return _render(request, "login.html", error=error)

    @app.post("/login")
    async def login(request: Request, username: str = Form(...), password: str = Form(...)):
        try:
            await require_csrf(request)
        except HTTPException:
            request.session.clear()
            return RedirectResponse("/login?session=expired", status_code=303)
        key = f"{request.client.host if request.client else 'unknown'}:{username.casefold()}"
        if login_is_limited(key):
            return _render(request, "login.html", status_code=429, error="Too many failed attempts. Try again in 10 minutes.")
        user = request.app.state.db.one("SELECT * FROM users WHERE username=? AND active=1", (username.strip(),))
        if not user or not verify_password(user["password_hash"], password):
            record_login_failure(key)
            return _render(request, "login.html", error="Invalid username or password.")
        clear_login_failures(key)
        request.session.clear()
        request.session["user_id"] = user["id"]
        request.session["lang"] = "en"
        csrf_token(request)
        destination = "/change-password" if user["must_change_password"] else "/"
        return RedirectResponse(destination, status_code=303)

    @app.post("/logout")
    async def logout(request: Request):
        await require_csrf(request)
        user_id = request.session.get("user_id")
        if user_id:
            request.app.state.runs.delete_user_runs(user_id)
        request.session.clear()
        return _redirect_login()

    @app.get("/change-password", response_class=HTMLResponse)
    def change_password_page(request: Request):
        if not _current_user(request):
            return _redirect_login()
        return _render(request, "change_password.html")

    @app.post("/change-password")
    async def change_password(request: Request, password: str = Form(...), confirm: str = Form(...)):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            return _redirect_login()
        error = validate_password(password)
        if password != confirm:
            error = "Passwords do not match."
        if error:
            return _render(request, "change_password.html", error=error)
        request.app.state.db.execute(
            "UPDATE users SET password_hash=?,must_change_password=0,updated_at=? WHERE id=?",
            (hash_password(password), utcnow(), user["id"]),
        )
        _flash(request, "Password changed successfully.")
        return RedirectResponse("/", status_code=303)

    def create_raw_draft_from_content(
        request: Request, user, filename: str, content: bytes, sampling_unit: str,
        sample_size: int, sheet_name: str | None = None,
    ):
        parsed = parse_raw_workbook(content, filename, sheet_name)
        criteria = request.app.state.criteria.snapshot()
        payload = create_payload(parsed, filename, sampling_unit, sample_size, criteria)
        draft = request.app.state.raw_audits.create(user["id"], payload)
        request.app.state.criteria.mark_used([item["id"] for item in criteria])
        request.app.state.db.log_event(user["id"], "raw_audit_created", draft.selected_count)
        return draft

    @app.get("/raw-audits", response_class=HTMLResponse)
    def raw_audit_list(request: Request):
        user = _current_user(request)
        if not user:
            return _redirect_login()
        if user["must_change_password"]:
            return RedirectResponse("/change-password", status_code=303)
        drafts = request.app.state.raw_audits.list(user["id"], user["role"] == "admin")
        history = request.app.state.performance.closed_history(user["id"], user["role"] == "admin")
        return _render(request, "upload.html", drafts=drafts, history=history)

    @app.post("/raw-audits")
    async def create_raw_audit(
        request: Request,
        raw_file: UploadFile = File(...),
        sampling_unit: str = Form("doctor_day"),
        sample_size: int = Form(2),
    ):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            return _redirect_login()
        if user["must_change_password"]:
            return RedirectResponse("/change-password", status_code=303)
        filename = raw_file.filename or ""
        if not filename.casefold().endswith((".xls", ".xlsx")):
            drafts = request.app.state.raw_audits.list(user["id"], user["role"] == "admin")
            return _render(request, "upload.html", drafts=drafts, error="Raw patient reports must be .xls or .xlsx files.")
        content = await raw_file.read(request.app.state.settings.max_upload_bytes + 1)
        if len(content) > request.app.state.settings.max_upload_bytes:
            drafts = request.app.state.raw_audits.list(user["id"], user["role"] == "admin")
            return _render(request, "upload.html", drafts=drafts, error="The workbook exceeds the upload size limit.")
        try:
            draft = create_raw_draft_from_content(
                request, user, filename, content, sampling_unit, sample_size,
            )
            return RedirectResponse(f"/raw-audits/{draft.id}", status_code=303)
        except MultipleRawSheetsError as exc:
            pending = request.app.state.runs.add_pending_raw(
                user["id"], filename, content, exc.sheets, sampling_unit, sample_size,
            )
            return _render(request, "select_raw_sheet.html", run=pending)
        except (WorkbookError, RawAuditError) as exc:
            drafts = request.app.state.raw_audits.list(user["id"], user["role"] == "admin")
            return _render(request, "upload.html", drafts=drafts, error=str(exc), issues=getattr(exc, "issues", []))

    @app.post("/raw-audits/pending/{run_id}/select-sheet")
    async def select_raw_sheet(request: Request, run_id: str, sheet_name: str = Form(...)):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            return _redirect_login()
        pending = request.app.state.runs.get(run_id, user["id"])
        if not isinstance(pending, PendingRawRun):
            raise HTTPException(status_code=404, detail="Raw upload expired or not found")
        try:
            draft = create_raw_draft_from_content(
                request, user, pending.filename, pending.workbook, pending.sampling_unit,
                pending.sample_size, sheet_name,
            )
            request.app.state.runs.delete(run_id, user["id"])
            return RedirectResponse(f"/raw-audits/{draft.id}", status_code=303)
        except (WorkbookError, RawAuditError) as exc:
            return _render(
                request, "select_raw_sheet.html", run=pending, error=str(exc),
                issues=getattr(exc, "issues", []),
            )

    @app.get("/raw-audits/{draft_id}", response_class=HTMLResponse)
    def review_raw_audit(request: Request, draft_id: str):
        user = _current_user(request)
        if not user:
            return _redirect_login()
        draft = _raw_draft(request, draft_id, user)
        if draft is None:
            return _render(request, "expired.html", status_code=404)
        groups = grouped_samples(draft.payload)
        owner = request.app.state.db.one("SELECT display_name FROM users WHERE id=?", (draft.owner_user_id,))
        return _render(
            request, "raw_audit.html", draft=draft, groups=groups, criteria=draft.payload["criteria"],
            sample_answer=sample_answer, sample_is_complete=sample_is_complete,
            owner_name=owner["display_name"] if owner else "Unknown user",
        )

    @app.put("/raw-audits/{draft_id}/samples/{sample_id}")
    async def save_raw_sample(request: Request, draft_id: str, sample_id: str, update: SampleUpdate):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        draft = _raw_draft(request, draft_id, user)
        if draft is None:
            raise HTTPException(status_code=404, detail="Audit draft expired or not found")
        try:
            values = dict(update.answers or {})
            for field in ("progress", "consent", "plan"):
                value = getattr(update, field)
                if value is not None:
                    values[field] = value
            if not values:
                raise RawAuditError("At least one checklist answer is required.")
            sample = next((item for item in draft.payload["samples"] if item["id"] == sample_id), None)
            changes = [] if sample is None else [
                {"sample_id": sample_id, "doctor_id": sample.get("doctor_id"), "criterion_id": key,
                 "previous": sample_answer(sample, key), "value": value}
                for key, value in values.items() if sample_answer(sample, key) != value
            ]
            if first_checks.enabled(draft.payload) and update.version is None:
                raise RawAuditError("The current audit version is required.")
            update_sample(draft.payload, sample_id, values,
                          {k: v.model_dump() for k, v in (update.followups or {}).items()}, user["id"])
            callback = None
            if draft.status == "finalized":
                callback = lambda db, payload: request.app.state.performance.record_corrections(
                    draft.id, payload, changes, user["id"], connection=db,
                )
            saved = request.app.state.raw_audits.save(draft, update.version, callback)
        except DraftConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RawAuditError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "status": "saved", "completed": saved.completed_count,
            "selected": saved.selected_count, "percent": saved.percent_complete,
            "version": saved.revision, "correction_deadline": saved.correction_deadline,
            "performance": request.app.state.performance.audit_score(saved.id) if saved.status == "finalized" else None,
            "progress": progress_summary(saved.payload), "export_state": saved.export_state,
            "first_checks": first_checks.summary(saved.payload),
            "readiness": request.app.state.performance.readiness_score(saved.id) if saved.status == "finalized" else None,
        }

    @app.put("/raw-audits/{draft_id}/answers")
    async def save_raw_answers(request: Request, draft_id: str, update: BulkAnswerUpdate):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        draft = _raw_draft(request, draft_id, user)
        if draft is None:
            raise HTTPException(status_code=404, detail="Audit draft expired or not found")
        try:
            samples = {item["id"]: item for item in draft.payload.get("samples", [])}
            changes = []
            for item in update.updates:
                sample = samples.get(item.sample_id)
                previous = sample_answer(sample, item.criterion_id) if sample else None
                if sample and previous != item.value:
                    changes.append({"sample_id": item.sample_id, "doctor_id": sample.get("doctor_id"),
                                    "criterion_id": item.criterion_id, "previous": previous, "value": item.value})
            bulk_update_samples(draft.payload, [item.model_dump() for item in update.updates], user["id"])
            callback = None
            if draft.status == "finalized":
                callback = lambda db, payload: request.app.state.performance.record_corrections(
                    draft.id, payload, changes, user["id"], connection=db,
                )
            saved = request.app.state.raw_audits.save(draft, update.version, callback)
            request.app.state.db.log_event(user["id"], "raw_audit_bulk_update", len(update.updates))
        except DraftConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RawAuditError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "status": "saved", "completed": saved.completed_count, "selected": saved.selected_count,
            "percent": saved.percent_complete, "version": saved.revision,
            "correction_deadline": saved.correction_deadline,
            "performance": request.app.state.performance.audit_score(saved.id) if saved.status == "finalized" else None,
            "progress": progress_summary(saved.payload), "export_state": saved.export_state,
            "first_checks": first_checks.summary(saved.payload),
            "readiness": request.app.state.performance.readiness_score(saved.id) if saved.status == "finalized" else None,
        }

    def save_first_check_action(request, draft, version):
        saved = request.app.state.raw_audits.save(draft, version, after_save=(
            (lambda db, payload: request.app.state.performance.sync_first_checks(draft.id, payload, db))
            if draft.status == "finalized" else None
        ))
        return first_check_response(request, saved)

    def first_check_response(request, draft):
        return {"status": "saved", "version": draft.revision, "progress": progress_summary(draft.payload),
                "first_checks": first_checks.summary(draft.payload), "export_state": draft.export_state,
                "performance": request.app.state.performance.audit_score(draft.id) if draft.status == "finalized" else None,
                "readiness": request.app.state.performance.readiness_score(draft.id) if draft.status == "finalized" else None}

    def tracking_draft(request, draft_id, admin=False):
        user = _current_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        if admin and user["role"] != "admin":
            raise HTTPException(status_code=403, detail="Administrator access required")
        draft = _raw_draft(request, draft_id, user)
        if draft is None:
            raise HTTPException(status_code=404, detail="Audit draft expired or not found")
        return user, draft

    @app.put("/raw-audits/{draft_id}/samples/{sample_id}/first-check")
    async def confirm_patient(request: Request, draft_id: str, sample_id: str, update: FirstCheckConfirm):
        await require_csrf(request)
        user, draft = tracking_draft(request, draft_id)
        try:
            replayed, signature = first_checks.operation_replayed(draft.payload, update.request_id, "confirm", user["id"], sample_id)
            if replayed:
                return first_check_response(request, draft)
            first_checks.confirm_first_check(draft.payload, sample_id, user["id"])
            draft.payload.setdefault("first_check_operations", {})[update.request_id] = signature
            return save_first_check_action(request, draft, update.version)
        except DraftConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RawAuditError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.put("/raw-audits/{draft_id}/first-check/auto-confirm")
    async def set_auto_first_check(request: Request, draft_id: str, update: AutoFirstCheckConfirm):
        await require_csrf(request)
        user, draft = tracking_draft(request, draft_id)
        try:
            replayed, signature = first_checks.operation_replayed(
                draft.payload, update.request_id, "auto-confirm", user["id"], update.enabled,
            )
            if replayed:
                return first_check_response(request, draft)
            first_checks.set_auto_confirmation(draft.payload, update.enabled, user["id"])
            draft.payload.setdefault("first_check_operations", {})[update.request_id] = signature
            return save_first_check_action(request, draft, update.version)
        except DraftConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RawAuditError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/raw-audits/{draft_id}/reminders")
    async def record_reminder(request: Request, draft_id: str, update: ReminderRecord):
        await require_csrf(request)
        user, draft = tracking_draft(request, draft_id)
        targets = [t.model_dump() for t in update.targets]
        try:
            replayed, signature = first_checks.operation_replayed(draft.payload, update.request_id, "reminder", user["id"],
                                                                 {"targets": targets, "sent_at": update.sent_at})
            if replayed:
                return first_check_response(request, draft)
            first_checks.log_reminder(draft.payload, targets, update.sent_at, user["id"])
            draft.payload.setdefault("first_check_operations", {})[update.request_id] = signature
            return save_first_check_action(request, draft, update.version)
        except DraftConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RawAuditError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.put("/raw-audits/{draft_id}/samples/{sample_id}/first-check/amend")
    async def amend_patient(request: Request, draft_id: str, sample_id: str, update: FirstCheckAmend):
        await require_csrf(request)
        user, draft = tracking_draft(request, draft_id, admin=True)
        try:
            first_checks.amend_first_check(draft.payload, sample_id, update.answers, update.reason, user["id"])
            return save_first_check_action(request, draft, update.version)
        except DraftConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except RawAuditError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/raw-audits/{draft_id}/samples/{sample_id}/replace")
    async def replace_raw_sample(
        request: Request, draft_id: str, sample_id: str, reason: str = Form(...),
    ):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            return _redirect_login()
        draft = _raw_draft(request, draft_id, user)
        if draft is None:
            raise HTTPException(status_code=404, detail="Audit draft expired or not found")
        try:
            replace_sample(draft.payload, sample_id, reason)
            request.app.state.raw_audits.save(draft)
            _flash(request, "The sampled patient was replaced.")
        except RawAuditError as exc:
            _flash(request, str(exc), "error")
        return RedirectResponse(f"/raw-audits/{draft_id}", status_code=303)

    def make_active_from_draft(request: Request, draft, user) -> ActiveRun:
        parsed = payload_to_parsed_audit(draft.payload)
        filename = f"raw:{draft.payload['source_filename']}"
        run = _make_active(request, filename, parsed, raw_audit_id=draft.id)
        run.audit_content_version = draft.payload.get("content_version", 1)
        draft.payload["message_run_id"] = run.id
        request.app.state.raw_audits.save(draft)
        return run

    @app.post("/raw-audits/{draft_id}/finalize")
    async def finalize_raw_audit(request: Request, draft_id: str):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            return _redirect_login()
        draft = _raw_draft(request, draft_id, user)
        if draft is None:
            raise HTTPException(status_code=404, detail="Audit draft expired or not found")
        try:
            if draft.status != "in_progress":
                raise RawAuditError("This audit has already been finalized.")
            if first_checks.enabled(draft.payload) and any(not s.get("first_check") for s in draft.payload["samples"]):
                raise RawAuditError("Confirm every patient's first check before finalizing the audit.")
            payload_to_parsed_audit(draft.payload)
            now = datetime.now(timezone.utc)
            deadline = now + timedelta(days=14)
            directory = DoctorDirectory(request.app.state.db)
            for sample in draft.payload.get("samples", []):
                doctor = directory.match(sample["candidate"]["doctor"])
                sample["doctor_id"] = doctor.id if doctor else None
                sample["baseline_answers"] = {
                    criterion["id"]: sample_answer(sample, criterion["id"])
                    for criterion in draft.payload["criteria"]
                }
            draft.payload["status"] = "finalized"
            draft.payload["finalized_at"] = now.isoformat()
            draft.payload["correction_deadline"] = deadline.isoformat()
            draft = request.app.state.raw_audits.save(
                draft, after_save=lambda db, payload: request.app.state.performance.finalize(
                    draft.id, draft.owner_user_id, payload, connection=db,
                ),
            )
            run = make_active_from_draft(request, draft, user)
            request.app.state.db.log_event(user["id"], "raw_audit_finalized", draft.selected_count)
            return RedirectResponse(f"/runs/{run.id}", status_code=303)
        except RawAuditError as exc:
            groups = grouped_samples(draft.payload)
            return _render(request, "raw_audit.html", draft=draft, groups=groups, criteria=draft.payload["criteria"], sample_answer=sample_answer, sample_is_complete=sample_is_complete, error=str(exc), status_code=422)

    @app.post("/raw-audits/{draft_id}/continue")
    async def continue_raw_audit(request: Request, draft_id: str):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            return _redirect_login()
        draft = _raw_draft(request, draft_id, user)
        if draft is None or draft.status != "finalized":
            raise HTTPException(status_code=404, detail="Finalized audit not found")
        run = make_active_from_draft(request, draft, user)
        return RedirectResponse(f"/runs/{run.id}", status_code=303)

    @app.get("/raw-audits/{draft_id}/workbook")
    def download_detailed_audit(request: Request, draft_id: str):
        user = _current_user(request)
        if not user:
            return _redirect_login()
        draft = _raw_draft(request, draft_id, user)
        if draft is None or draft.status != "finalized":
            raise HTTPException(status_code=404, detail="Finalized audit not found")
        content, filename = generate_detailed_workbook(draft.payload)
        return Response(
            content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=_download_headers(filename, "detailed-audit.xlsx"),
        )

    @app.post("/raw-audits/{draft_id}/cancel")
    async def cancel_raw_audit(request: Request, draft_id: str):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            return _redirect_login()
        draft = _raw_draft(request, draft_id, user)
        if draft is None:
            raise HTTPException(status_code=404, detail="Audit draft expired or not found")
        message_run_id = draft.payload.get("message_run_id")
        if message_run_id:
            request.app.state.runs.delete(message_run_id, user["id"])
        request.app.state.raw_audits.delete(draft_id)
        request.app.state.db.log_event(user["id"], "raw_audit_cancelled", draft.selected_count)
        _flash(request, "Audit draft deleted.")
        return RedirectResponse("/", status_code=303)

    def agreement_user(request):
        user = _current_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        if user["must_change_password"]:
            raise HTTPException(status_code=403, detail="Change your password before uploading agreements.")
        return user

    def make_agreement_run(request, user, filename, content, sheet, report_date, run_id=None):
        parsed = parse_agreements(content, sheet)
        groups = group_agreements(parsed, request.app.state.db)
        generated = generate_agreement_messages(parsed, request.app.state.db, report_date, groups=groups)
        return request.app.state.runs.add_active(
            user["id"], filename, parsed.sheet, report_date, report_date, len(parsed.rows),
            generated.messages, generated.warnings, run_id=run_id, kind="agreements",
            excluded_count=parsed.excluded_count, agreement_groups=groups,
        )

    @app.get("/agreements", response_class=HTMLResponse)
    def agreements_page(request: Request):
        user = _current_user(request)
        if not user:
            return _redirect_login()
        if user["must_change_password"]:
            return RedirectResponse("/change-password", status_code=303)
        return _render(request, "agreements.html", today=default_report_date().isoformat())

    @app.post("/agreements")
    async def upload_agreements(request: Request):
        user = agreement_user(request)
        # Raw binary upload avoids multipart's automatic temporary-file spooling.
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/octet-stream":
            raise HTTPException(status_code=415, detail="Upload an Excel file from the Agreements page.")
        await require_csrf(request)
        filename = unquote(request.headers.get("X-Workbook-Name", "")).replace("\\", "/").rsplit("/", 1)[-1]
        if not filename.lower().endswith(".xlsx") or len(filename) > 255:
            raise HTTPException(status_code=422, detail="Only .xlsx files are supported.")
        try:
            value = request.headers.get("X-Report-Date", "")
            report_date = date.fromisoformat(value) if value else default_report_date(filename)
        except ValueError:
            raise HTTPException(status_code=422, detail="Enter a valid report date.")
        content = bytearray()
        async for chunk in request.stream():
            if len(content) + len(chunk) > request.app.state.settings.max_upload_bytes:
                raise HTTPException(status_code=413, detail="The workbook exceeds the upload size limit.")
            content.extend(chunk)
        try:
            sheets = discover_agreement_sheets(content)
            if len(sheets) > 1:
                pending = request.app.state.runs.add_pending_agreements(user["id"], filename, bytes(content), sheets, report_date)
                return {"location": f"/agreements/{pending.id}/select-sheet"}
            run = make_agreement_run(request, user, filename, content, sheets[0], report_date)
            return {"location": f"/runs/{run.id}"}
        except WorkbookError as exc:
            return JSONResponse(status_code=422, content={"detail": str(exc), "issues": [vars(issue) for issue in exc.issues]})

    @app.get("/agreements/{run_id}/select-sheet", response_class=HTMLResponse)
    def agreement_sheets(request: Request, run_id: str):
        user = agreement_user(request)
        pending = request.app.state.runs.get(run_id, user["id"])
        if not isinstance(pending, PendingAgreementRun):
            return _render(request, "expired.html", status_code=404)
        return _render(request, "agreements.html", pending=pending)

    @app.post("/agreements/{run_id}/select-sheet")
    async def select_agreement_sheet(request: Request, run_id: str, sheet_name: str = Form(...)):
        await require_csrf(request)
        user = agreement_user(request)
        pending = request.app.state.runs.get(run_id, user["id"])
        if not isinstance(pending, PendingAgreementRun):
            raise HTTPException(status_code=404, detail="Run expired or not found")
        try:
            if sheet_name not in pending.sheets:
                raise WorkbookError("Select one of the available agreement sheets.")
            run = make_agreement_run(request, user, pending.filename, pending.workbook,
                                     sheet_name, pending.report_date, pending.id)
            pending.workbook = b""
            return RedirectResponse(f"/runs/{run.id}", status_code=303)
        except WorkbookError as exc:
            return _render(request, "agreements.html", pending=pending, error=str(exc), issues=exc.issues, status_code=422)

    @app.get("/agreements/{run_id}/doctors/export")
    def download_agreement_doctors(request: Request, run_id: str, doctor_index: int | None = None):
        user = agreement_user(request)
        run = request.app.state.runs.get(run_id, user["id"])
        if not isinstance(run, ActiveRun) or run.kind != "agreements":
            raise HTTPException(status_code=404, detail="Run expired or not found")
        if not run.agreement_groups:
            raise HTTPException(status_code=422, detail="No positive-balance entries to export")
        if doctor_index is None:
            content, filename = export_all_doctor_agreements(run.agreement_groups, run.start_date)
            media_type = "application/zip"
            fallback = "Agreement doctor sheets.zip"
        else:
            if not 0 <= doctor_index < len(run.agreement_groups):
                raise HTTPException(status_code=404, detail="Doctor sheet not found")
            content, filename = export_doctor_agreements(run.agreement_groups[doctor_index], run.start_date)
            media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            fallback = f"Agreement doctor {doctor_index + 1}.xlsx"
        return Response(content, media_type=media_type,
                        headers={**_download_headers(filename, fallback), "Cache-Control": "no-store"})

    @app.post("/agreements/{run_id}/cancel")
    async def cancel_agreements(request: Request, run_id: str):
        await require_csrf(request)
        user = agreement_user(request)
        run = request.app.state.runs.get(run_id, user["id"])
        if not isinstance(run, (PendingAgreementRun, ActiveRun)) or run.kind != "agreements":
            raise HTTPException(status_code=404, detail="Run expired or not found")
        request.app.state.runs.delete(run_id, user["id"])
        return RedirectResponse("/agreements", status_code=303)

    @app.post("/runs")
    async def create_run(request: Request, audit_file: UploadFile = File(...)):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            return _redirect_login()
        if user["must_change_password"]:
            return RedirectResponse("/change-password", status_code=303)
        filename = audit_file.filename or ""
        if not filename.lower().endswith(".xlsx"):
            return _render(request, "upload.html", error="Only .xlsx files are supported.")
        content = await audit_file.read(request.app.state.settings.max_upload_bytes + 1)
        if len(content) > request.app.state.settings.max_upload_bytes:
            return _render(request, "upload.html", error="The workbook exceeds the upload size limit.")
        try:
            criteria = request.app.state.criteria.snapshot()
            sheets = discover_audit_sheets(content, criteria)
            if not sheets:
                raise WorkbookError("No sheet contains all required audit columns.")
            if len(sheets) > 1:
                pending = request.app.state.runs.add_pending(user["id"], filename, content, sheets)
                return _render(request, "select_sheet.html", run=pending)
            parsed = parse_workbook(content, sheets[0], criteria)
            request.app.state.criteria.mark_used([item["id"] for item in parsed.criteria])
            run = _make_active(request, filename, parsed)
            return RedirectResponse(f"/runs/{run.id}", status_code=303)
        except WorkbookError as exc:
            return _render(request, "upload.html", error=str(exc), issues=exc.issues)

    @app.post("/runs/{run_id}/select-sheet")
    async def select_sheet(request: Request, run_id: str, sheet_name: str = Form(...)):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            return _redirect_login()
        pending = request.app.state.runs.get(run_id, user["id"])
        if not isinstance(pending, PendingRun) or isinstance(pending, PendingAgreementRun):
            raise HTTPException(status_code=404, detail="Run expired or not found")
        try:
            criteria = request.app.state.criteria.snapshot()
            parsed = parse_workbook(pending.workbook, sheet_name, criteria)
            request.app.state.criteria.mark_used([item["id"] for item in parsed.criteria])
            run = _make_active(request, pending.filename, parsed, pending.id)
            return RedirectResponse(f"/runs/{run.id}", status_code=303)
        except WorkbookError as exc:
            return _render(request, "select_sheet.html", run=pending, error=str(exc), issues=exc.issues)

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def review_run(request: Request, run_id: str):
        user = _current_user(request)
        if not user:
            return _redirect_login()
        run = request.app.state.runs.get(run_id, user["id"])
        if not isinstance(run, ActiveRun):
            return _render(request, "expired.html", status_code=404)
        return _render(request, "agreement_review.html" if run.kind == "agreements" else "review.html",
                       run=run, period_label=period_label(run.start_date, run.end_date))

    @app.put("/runs/{run_id}/messages/{doctor_id}")
    async def update_message(request: Request, run_id: str, doctor_id: str, update: MessageUpdate):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        run = request.app.state.runs.get(run_id, user["id"])
        if not isinstance(run, ActiveRun):
            raise HTTPException(status_code=404, detail="Run expired or not found")
        if not update.message.strip() or len(update.message) > 20_000:
            raise HTTPException(status_code=422, detail="Message must contain 1–20,000 characters")
        if run.kind == "agreements" and any(
            not (character in "\t\n\r" or "\x20" <= character <= "\ud7ff" or
                 "\ue000" <= character <= "\ufffd" or "\U00010000" <= character <= "\U0010ffff")
            for character in update.message
        ):
            raise HTTPException(status_code=422, detail="Message contains unsupported control characters.")
        for item in run.messages:
            if item.recipient_key == doctor_id and item in run.ready:
                if update.version is not None and update.version != item.version:
                    raise HTTPException(status_code=409, detail="Message changed elsewhere. Reload and review again.")
                if item.message != update.message:
                    item.message = update.message
                    item.version += 1
                    item.reviewed = False
                return {"status": "saved", "version": item.version, "reviewed": item.reviewed,
                        "reviewed_count": run.reviewed_count, "can_export": run.can_export}
        raise HTTPException(status_code=404, detail="Doctor message not found")

    @app.put("/runs/{run_id}/messages/{doctor_id}/review")
    async def review_message(request: Request, run_id: str, doctor_id: str, update: MessageReviewUpdate):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        run = request.app.state.runs.get(run_id, user["id"])
        if not isinstance(run, ActiveRun):
            raise HTTPException(status_code=404, detail="Run expired or not found")
        for item in run.ready:
            if item.recipient_key == doctor_id:
                if update.version != item.version:
                    raise HTTPException(status_code=409, detail="Message changed elsewhere. Reload and review again.")
                item.reviewed = update.reviewed
                return {"version": item.version, "reviewed": item.reviewed,
                        "reviewed_count": run.reviewed_count, "can_export": run.can_export}
        raise HTTPException(status_code=404, detail="Exportable doctor message not found")

    @app.post("/runs/{run_id}/export")
    async def download_export(request: Request, run_id: str):
        await require_csrf(request)
        user = _current_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required")
        run = request.app.state.runs.get(run_id, user["id"])
        if not isinstance(run, ActiveRun):
            raise HTTPException(status_code=404, detail="Run expired or not found")
        if not run.ready:
            raise HTTPException(status_code=422, detail="No ready messages to export")
        if not run.can_export:
            raise HTTPException(status_code=422, detail="Review every exportable message before exporting.")
        draft = None
        if run.raw_audit_id:
            draft = _raw_draft(request, run.raw_audit_id, user)
            if draft is None:
                raise HTTPException(status_code=404, detail="Audit draft expired or not found")
            if draft.payload.get("content_version", 1) != run.audit_content_version:
                raise HTTPException(status_code=409, detail="Audit changed. Return to the audit and regenerate messages.")
        content, filename = export_run(run)
        if draft:
            draft.payload["last_export"] = {
                "at": utcnow(), "content_version": run.audit_content_version,
                "exported_count": len(run.ready), "excluded_count": len(run.unresolved),
            }
            try:
                request.app.state.raw_audits.save(draft, after_save=lambda db, payload: db.execute(
                    "INSERT INTO audit_log(user_id,action,export_count,created_at) VALUES(?,?,?,?)",
                    (user["id"], "export", len(run.ready), utcnow()),
                ))
            except DraftConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        elif run.kind != "agreements":
            request.app.state.db.log_event(user["id"], "export", len(run.ready))
        request.app.state.runs.delete(run_id, user["id"])
        return Response(
            content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/admin/performance", response_class=HTMLResponse)
    def performance_page(
        request: Request, range: str = "90", doctor_id: str | None = None,
        criterion_id: str | None = None,
    ):
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        try:
            selected_doctor = int(doctor_id) if doctor_id else None
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid doctor identifier")
        data = request.app.state.performance.dashboard(range, selected_doctor, criterion_id or None)
        return _render(
            request, "performance.html", data=data,
            doctors=DoctorDirectory(request.app.state.db).list(),
            criteria=request.app.state.criteria.snapshot(active_only=False),
        )

    @app.get("/admin/performance/export")
    def performance_download(
        request: Request, range: str = "90", doctor_id: str | None = None,
        criterion_id: str | None = None,
    ):
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        try:
            selected_doctor = int(doctor_id) if doctor_id else None
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid doctor identifier")
        data = request.app.state.performance.dashboard(range, selected_doctor, criterion_id or None)
        content, filename = export_performance(data)
        return Response(
            content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={**_download_headers(filename, filename), "Cache-Control": "no-store"},
        )

    @app.get("/admin/doctors", response_class=HTMLResponse)
    def doctors_page(request: Request):
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        return _render(request, "doctors.html", doctors=DoctorDirectory(request.app.state.db).list())

    @app.get("/admin/doctors/new", response_class=HTMLResponse)
    def doctor_new_page(request: Request):
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        return _render(request, "doctor_form.html", doctor=None)

    @app.get("/admin/doctors/{doctor_id}", response_class=HTMLResponse)
    def doctor_edit_page(request: Request, doctor_id: int):
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        doctor = next((d for d in DoctorDirectory(request.app.state.db).list() if d["id"] == doctor_id), None)
        if not doctor:
            raise HTTPException(status_code=404)
        return _render(request, "doctor_form.html", doctor=doctor)

    async def save_doctor(request: Request, doctor_id: int | None):
        await require_csrf(request)
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        form = await request.form()
        canonical = str(form.get("canonical_ar", "")).strip()
        first = str(form.get("first_name", "")).strip()
        last = str(form.get("last_name", "")).strip()
        salutation = str(form.get("salutation", "")).strip()
        phone = str(form.get("phone", "")).strip() or None
        active = 1 if form.get("active") else 0
        try:
            export_order = int(str(form.get("export_order", "0")))
        except ValueError:
            export_order = 0
        aliases = [line.strip() for line in str(form.get("aliases", "")).splitlines() if line.strip()]
        if canonical and canonical not in aliases:
            aliases.insert(0, canonical)
        if not all([canonical, first, last, salutation]) or export_order < 1:
            return _render(request, "doctor_form.html", doctor=_doctor_form_values(form), error="All name fields and a positive export order are required.")
        try:
            phone_key = normalize_phone(phone)
        except ValueError as exc:
            return _render(request, "doctor_form.html", doctor=_doctor_form_values(form), error=str(exc))
        now = utcnow()
        try:
            with request.app.state.db.connect() as db:
                if doctor_id is None:
                    cursor = db.execute(
                        "INSERT INTO doctors(canonical_ar,first_name,last_name,salutation,phone,phone_key,active,export_order,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (canonical, first, last, salutation, phone, phone_key, active, export_order, now, now),
                    )
                    doctor_id = cursor.lastrowid
                else:
                    db.execute(
                        "UPDATE doctors SET canonical_ar=?,first_name=?,last_name=?,salutation=?,phone=?,phone_key=?,active=?,export_order=?,updated_at=? WHERE id=?",
                        (canonical, first, last, salutation, phone, phone_key, active, export_order, now, doctor_id),
                    )
                    db.execute("DELETE FROM doctor_aliases WHERE doctor_id=?", (doctor_id,))
                for alias in aliases:
                    db.execute(
                        "INSERT INTO doctor_aliases(doctor_id,alias,normalized_alias) VALUES(?,?,?)",
                        (doctor_id, alias, normalize_doctor_name(alias)),
                    )
        except sqlite3.IntegrityError:
            return _render(request, "doctor_form.html", doctor=_doctor_form_values(form), error="That Arabic name, alias, or phone already belongs to another doctor.")
        _flash(request, "Doctor directory updated.")
        return RedirectResponse("/admin/doctors", status_code=303)

    @app.post("/admin/doctors/new")
    async def doctor_create(request: Request):
        return await save_doctor(request, None)

    @app.post("/admin/doctors/{doctor_id}")
    async def doctor_update(request: Request, doctor_id: int):
        return await save_doctor(request, doctor_id)

    @app.get("/admin/audit-criteria", response_class=HTMLResponse)
    def criteria_page(request: Request):
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        return _render(request, "criteria.html", criteria=request.app.state.criteria.list())

    async def criterion_values(request: Request):
        form = await request.form()
        return form, {
            "label_en": str(form.get("label_en", "")),
            "label_ar": str(form.get("label_ar", "")),
            "aliases": [line.strip() for line in str(form.get("aliases", "")).splitlines() if line.strip()],
            "message_complete": str(form.get("message_complete", "")),
            "message_missing": str(form.get("message_missing", "")),
            "message_na": str(form.get("message_na", "")),
            "active": bool(form.get("active")),
        }

    @app.post("/admin/audit-criteria")
    async def criterion_create(request: Request):
        await require_csrf(request)
        user, redirect = _require_admin(request)
        if redirect:
            return redirect
        _, values = await criterion_values(request)
        try:
            request.app.state.criteria.create(**values)
            request.app.state.db.log_event(user["id"], "audit_criterion_created")
            _flash(request, "Checklist item created.")
        except CriterionError as exc:
            _flash(request, str(exc), "error")
        return RedirectResponse("/admin/audit-criteria", status_code=303)

    @app.post("/admin/audit-criteria/{criterion_id}")
    async def criterion_update(request: Request, criterion_id: str):
        await require_csrf(request)
        user, redirect = _require_admin(request)
        if redirect:
            return redirect
        _, values = await criterion_values(request)
        try:
            request.app.state.criteria.update(criterion_id, **values)
            request.app.state.db.log_event(user["id"], "audit_criterion_updated")
            _flash(request, "Checklist item updated.")
        except CriterionError as exc:
            _flash(request, str(exc), "error")
        return RedirectResponse("/admin/audit-criteria", status_code=303)

    @app.post("/admin/audit-criteria/{criterion_id}/move")
    async def criterion_move(request: Request, criterion_id: str, direction: str = Form(...)):
        await require_csrf(request)
        user, redirect = _require_admin(request)
        if redirect:
            return redirect
        try:
            request.app.state.criteria.move(criterion_id, direction)
            request.app.state.db.log_event(user["id"], "audit_criteria_reordered")
        except CriterionError as exc:
            _flash(request, str(exc), "error")
        return RedirectResponse("/admin/audit-criteria", status_code=303)

    @app.post("/admin/audit-criteria/{criterion_id}/delete")
    async def criterion_delete(request: Request, criterion_id: str):
        await require_csrf(request)
        user, redirect = _require_admin(request)
        if redirect:
            return redirect
        try:
            request.app.state.criteria.delete(criterion_id)
            request.app.state.db.log_event(user["id"], "audit_criterion_deleted")
            _flash(request, "Unused checklist item deleted.")
        except CriterionError as exc:
            _flash(request, str(exc), "error")
        return RedirectResponse("/admin/audit-criteria", status_code=303)

    @app.get("/admin/template", response_class=HTMLResponse)
    def template_page(request: Request):
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        template = dict(request.app.state.db.one("SELECT * FROM message_templates WHERE id=1"))
        return _render(request, "template_form.html", template=template)

    @app.post("/admin/template")
    async def template_update(request: Request):
        await require_csrf(request)
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        form = await request.form()
        fields = ["clinic", "title", "intro", "clinical_text", "icd_text", "closing"]
        values = [str(form.get(field, "")).strip() for field in fields]
        if any(not value for value in values):
            template = dict(form)
            return _render(request, "template_form.html", template=template, error="Template fields cannot be blank.")
        assignments = ",".join(f"{field}=?" for field in fields)
        request.app.state.db.execute(
            f"UPDATE message_templates SET {assignments},clinical_enabled=?,icd_enabled=?,updated_at=? WHERE id=1",
            (*values, 1 if form.get("clinical_enabled") else 0, 1 if form.get("icd_enabled") else 0, utcnow()),
        )
        _flash(request, "Message template updated.")
        return RedirectResponse("/admin/template", status_code=303)

    @app.get("/admin/users", response_class=HTMLResponse)
    def users_page(request: Request):
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        users = request.app.state.db.all("SELECT id,username,display_name,role,active,must_change_password,created_at FROM users ORDER BY username")
        return _render(request, "users.html", users=users)

    @app.post("/admin/users")
    async def user_create(
        request: Request, username: str = Form(...), display_name: str = Form(...),
        role: str = Form(...), password: str = Form(...),
    ):
        await require_csrf(request)
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        error = validate_password(password)
        if role not in {"admin", "operator"}:
            error = "Invalid role."
        if error:
            users = request.app.state.db.all("SELECT * FROM users ORDER BY username")
            return _render(request, "users.html", users=users, error=error)
        try:
            request.app.state.db.execute(
                "INSERT INTO users(username,display_name,password_hash,role,active,must_change_password,created_at,updated_at) VALUES(?,?,?,?,1,1,?,?)",
                (username.strip(), display_name.strip(), hash_password(password), role, utcnow(), utcnow()),
            )
        except sqlite3.IntegrityError:
            users = request.app.state.db.all("SELECT * FROM users ORDER BY username")
            return _render(request, "users.html", users=users, error="Username already exists.")
        _flash(request, "User created with a temporary password.")
        return RedirectResponse("/admin/users", status_code=303)

    @app.post("/admin/users/{user_id}/toggle")
    async def user_toggle(request: Request, user_id: int):
        await require_csrf(request)
        actor, redirect = _require_admin(request)
        if redirect:
            return redirect
        if actor["id"] == user_id:
            _flash(request, "You cannot disable your own account.", "error")
        else:
            request.app.state.db.execute("UPDATE users SET active=1-active,updated_at=? WHERE id=?", (utcnow(), user_id))
            _flash(request, "User status updated.")
        return RedirectResponse("/admin/users", status_code=303)

    @app.post("/admin/users/{user_id}/reset")
    async def user_reset(request: Request, user_id: int, password: str = Form(...)):
        await require_csrf(request)
        _, redirect = _require_admin(request)
        if redirect:
            return redirect
        error = validate_password(password)
        if error:
            _flash(request, error, "error")
        else:
            request.app.state.db.execute(
                "UPDATE users SET password_hash=?,must_change_password=1,updated_at=? WHERE id=?",
                (hash_password(password), utcnow(), user_id),
            )
            request.app.state.runs.delete_user_runs(user_id)
            _flash(request, "Temporary password set; the user must change it at next sign-in.")
        return RedirectResponse("/admin/users", status_code=303)

    return app


