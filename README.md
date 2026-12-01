# Clinic Audit Messenger

I built Clinic Audit Messenger to make clinic documentation audits easier to run and follow up. It turns exported patient reports into a manageable random sample, records the auditor's checks, and prepares individual doctor messages and Excel reports from the results.

It is designed for clinic administrators, medical directors, and audit teams who work with Arabic and English reports. The interface supports both languages, including right-to-left layouts. The default checklist covers progress notes, consent signatures, and treatment plan signatures; administrators can change it to fit their workflow.

The application runs on your own machine or server. It uses FastAPI, SQLite, and locally served HTML, CSS, and JavaScript. Excel files are the integration boundary: it reads clinic-system exports and produces a four-column workbook for a separate WAPlusSender workflow. There is no direct clinic-system, WhatsApp, Meta, email, or SMS API connection, and the application does not send messages.

## Main workflow

1. **Configure the directory and checklist.** Add doctors, approved name aliases, international phone numbers, and the wording you want in messages.
2. **Upload a raw report.** Choose a random sample of 1–10 patients per doctor/day or per doctor/report period. Recognized reception and dental X-ray service sections are excluded.
3. **Audit the selected files.** Record Yes, No, or N/A in the worksheet. Use filters, bulk fill, copy/paste, and autosave. Replacing a selected patient requires a reason and draws from that group's remaining candidates.
4. **Confirm the first check.** Preserve the initial answers separately from later corrections. Optional automatic confirmation is off by default.
5. **Review and export.** Generate a detailed audit workbook and doctor messages. Mark every exportable message Reviewed before downloading the WAPlusSender workbook. Editing a message clears its review; changed audit results invalidate older message exports.

If a detailed audit workbook already exists, upload it directly and start at message review. Prepared imports do not enter the first-check performance ranking.

## Features

- Exact doctor/alias matching, with unmatched doctors and missing numbers shown explicitly. Partial exports include eligible reviewed recipients only.
- Configurable bilingual checklist items, import aliases, order, activation, and status-specific message text. Each raw audit keeps a snapshot of its checklist.
- First-check readiness and current completion tracked separately; N/A answers are excluded from scoring. Administrators can export a leaderboard and an editable Excel trend chart.
- Manual reminder records and explicitly verified follow-up outcomes. Generating an export never counts as sending a reminder.
- Reasoned administrator amendments to initial results, with original values and history retained in the encrypted draft.
- An **Agreements** workflow for positive remaining balances: one message per matched doctor and individual doctor Excel files, separately or as a ZIP. Repeated patient entries remain separate.
- Administrator and operator accounts, forced initial password changes, Argon2 password hashing, CSRF protection, and a login attempt limit.

## Requirements

- Python **3.12**, the release verification target, and pip.
- A modern browser with JavaScript enabled.
- Node.js **22 or newer** only for the JavaScript tests; no npm dependencies are needed.
- Docker with Compose if you prefer the container setup.

You do not need API keys, a WhatsApp account, or an existing database to start. A fresh installation creates an administrator and the default checklist, with **no doctor contacts or patient records**. External messaging software is only needed if you later choose to use the exported workbook outside this application.

## Install and start

Clone the repository and work from its root:

```sh
git clone https://github.com/ali-rocc/clinic-audit-messenger.git
cd clinic-audit-messenger
python -m venv .venv
```

Activate the environment:

```powershell
# Windows PowerShell
.\.venv\Scripts\Activate.ps1
```

```sh
# macOS / Linux
source .venv/bin/activate
```

Install the application, create private configuration, and start one worker:

```sh
python -m pip install -r requirements.txt
python scripts/configure.py
python -m uvicorn app.main:create_app --factory --env-file .env --host 127.0.0.1 --port 8000 --workers 1
```

Open <http://127.0.0.1:8000>. Sign in as `admin` using `APP_INITIAL_ADMIN_PASSWORD` from your generated `.env`, then change that password. The setup script generates two independent secrets and a random temporary password, and refuses to overwrite an existing `.env`.

The application reads environment variables. Uvicorn's `--env-file .env` loads the file for the command above; importing the application does not load it or initialize a database. Existing process environment values take precedence over the env file. Do not reuse another installation's `APP_DATA_DIR` for a demo.

## Try it with synthetic data

```sh
python scripts/generate_demo.py
```

This creates three fictional workbooks under ignored `data/demo/`, without modifying the database. Existing files are not overwritten.

1. In **Doctor directory → Add doctor**, enter `Demo Doctor` as the canonical name, `Demo` as the first name, `Doctor` as the last name, `Dr. Demo` as the salutation, and `1` as the export order. Leave the contact active.
2. For this local demo only, use the fictional number `+12025550100`. Never use demo contacts for real delivery.
3. Upload `data/demo/synthetic-raw.xlsx`, select one patient per doctor/period, fill every checklist answer, and confirm the first check.
4. Finalize, inspect the generated message, mark it Reviewed, and download the workbook. You can also download the detailed audit from the retained audit.
5. Try `synthetic-prepared.xlsx` through the prepared-workbook path and `agreements_20260105.xlsx` through Agreements.

Before using your own reports, replace the demo configuration with your approved directory, set the clinic name under **Message template**, and review every checklist and message. The optional fixed Clinical Template and ICD-10 findings are disabled by default; they are manually configured statements, not calculated audit results.

## Input formats

| Workflow | Supported input | Expected structure |
| --- | --- | --- |
| Raw report | `.xls` or `.xlsx` | English or Arabic semantic headers for Treated, File, Patient, Calling, Entry, and Exit; optional Clinic and Reception. Doctor section rows have the name in the Treated column and `Doctor name` in the File column. Each patient needs at least one dated event timestamp. |
| Prepared audit | `.xlsx` | Date, doctor, patient, file number, and recognized checklist columns. The generated detailed audit and synthetic prepared example demonstrate the format. |
| Agreements | `.xlsx` | `File No.`, `Patient Name`, `Doctor`, and `Remained`; column order may vary and extra columns are ignored. Only positive remaining balances are included. |

Multiple matching sheets require a choice. Report layouts outside these recognized formats need adaptation before import; this is not a universal EHR importer. Required audit fields reject invalid tri-state values and formulas. Workbook macros are not executed.

Agreement dates default to the date in `agreements_YYYYMMDD.xlsx`, or the current Riyadh date. The reserved doctor label `Clinic Team` creates a team message with a blank phone number and the configured clinic name; review it and assign a recipient outside this application before delivery. Agreement messages over 20,000 characters are excluded from the WhatsApp workbook. Doctor Excel files remain available for these groups and for unmatched doctors; download them before the WhatsApp export, which closes the session.

## Configuration

See [.env.example](.env.example). Keep `.env` private.

| Variable | Purpose / default |
| --- | --- |
| `APP_SECRET_KEY` | Required random session-signing secret, at least 32 characters. |
| `APP_DRAFT_ENCRYPTION_KEY` | Required separate random secret, at least 32 characters, used to derive the AES-GCM draft key. Keep it stable to read retained drafts. |
| `APP_INITIAL_ADMIN_PASSWORD` | Required bootstrap password; at least 10 characters with letters and numbers. Used only when creating the first account. Changing it does not reset an existing administrator. |
| `APP_DATA_DIR` | Database directory; `data` locally and `/data` in the container. |
| `APP_COOKIE_SECURE` | `false` for local HTTP; set `true` behind HTTPS. |
| `APP_BIND_ADDRESS` | Compose port binding; defaults to `127.0.0.1`. |
| `APP_RUN_TTL_SECONDS` | Lifetime of in-memory review sessions, default `1800` (30 minutes). |
| `APP_MAX_UPLOAD_BYTES` | Upload limit, default `20971520` (20 MiB). Keep proxy limits aligned. |
| `APP_RAW_DRAFT_TTL_SECONDS` | Initial raw-draft retention, default `1209600` (14 days). Finalized correction windows are 14 days. |

## Docker and deployment

Generate `.env` as above, then run:

```sh
docker compose up -d --build
```

The app binds to loopback port 8000 and stores SQLite in the `audit-data` named volume. The container runs as a non-root user with a read-only root filesystem and temporary `/tmp` storage. `/health` is the health-check endpoint.

For a shared installation, configure HTTPS and set `APP_COOKIE_SECURE=true`. Adapt [the Nginx example](deploy/nginx-audit-messenger.conf) with your hostname and certificate paths. Its agreement-upload and response-buffering settings are intended to avoid proxy temporary files. Restrict access to the backend: the container trusts forwarded proxy headers, so only a trusted proxy should reach it. Configure your own access controls, retention policy, backups, and host security before handling real records.

Use **one application worker**. Review sessions and login rate limits are process-local; multiple workers or replicas require redesigning that storage. A restart discards in-memory review and agreement sessions.

## Storage and maintenance

SQLite stores accounts, doctor contacts, templates, checklist settings, minimal audit events, performance aggregates, and encrypted raw-audit drafts. The entire database is **not** encrypted. Performance aggregates omit patient identifiers but remain linked to doctors. Raw candidates, checklist answers, first checks, and follow-up evidence are encrypted in drafts. Expired drafts are purged during startup/access cleanup; deletion from a live database does not remove old backups.

Message edits, prepared-import sessions, and agreement sessions live in memory. Agreement uploads and workbook generation use memory-only paths. Other multipart uploads can use framework temporary storage. Downloads, browser state, operating-system swap, proxy behavior, and your own backups need separate handling. Exported spreadsheets contain the identifiers and contact details needed for their workflow.

Keep backups outside the repository, protect both the database and the separate encryption key, and stop the service before making a filesystem copy. For a running container, SQLite's backup API can create a consistent snapshot:

```sh
docker compose exec audit-messenger python -c "import sqlite3; s=sqlite3.connect('/data/app.db'); d=sqlite3.connect('/data/app-backup.db'); s.backup(d); d.close(); s.close()"
docker compose cp audit-messenger:/data/app-backup.db ./app-backup.db
```

To restore, stop the service, replace the volume's database with the backup, preserve ownership and the matching draft key, and restart. Test restoration in a separate environment first.

The reset tool **deletes audit drafts, performance history, reminder aggregates, corrections, and audit logs**, while retaining accounts, contacts, templates, and checklist configuration. Back up first and stop the app:

```sh
docker compose stop audit-messenger
docker compose run --rm --no-deps -T --entrypoint python audit-messenger -m app.reset_audit_data
docker compose up -d audit-messenger
```

For local use, stop the server and run `python -m dotenv -f .env run -- python -m app.reset_audit_data` from the repository root. Confirm that `.env` points at the intended database.

## Testing

```sh
python -m pip install -r requirements-dev.txt
python -m pytest
node --test tests/progress_client.test.cjs
python scripts/check_release.py
```

Tests generate their own fictional workbooks and temporary databases. They cover parsing, exact matching, encrypted drafts, configurable checklists, first checks, reminders, review gates, agreements, Excel/chart exports, reset behavior, and startup from an empty directory. `xlwt` is test-only and generates legacy `.xls` fixtures. `httpx` is also test-only. No credentials, production workbooks, or live outbound actions are required.

See [release verification](RELEASE_CHECKS.md) for the completed checks and their limits. GitHub Actions repeats the tests, artifact checks, dependency audit, and isolated container smoke test.

## Limitations

This is a documentation-audit workflow, not a clinical decision system. First-check readiness measures the recorded audit result, not compliance with a clinical deadline. Reminder outcomes depend on operator-entered evidence. The UI is bilingual, while default outgoing message text is English and the detailed audit workbook uses Arabic labels.

The WAPlusSender export follows the implemented four-column format, including its `Massege` header spelling. Compatibility with every external sender version and actual delivery are not verified by this application. Operators must review recipients, content, and their external messaging setup themselves.

This public release contains source code and synthetic examples only. It does not include an operational directory, customer data, deployment credentials, or evidence from a working clinic.

## License

[MIT](LICENSE). Built by [ali-rocc](https://github.com/ali-rocc).
