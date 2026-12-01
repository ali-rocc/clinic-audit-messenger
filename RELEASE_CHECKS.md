# Public release verification

Verified on 1 December 2026 using synthetic data only.

| Check | Result |
| --- | --- |
| Clean Windows Python 3.12 environment | Installed the published requirements successfully; `pip check` passed. |
| Fresh local clone | All 101 Python tests passed without private workbooks, an existing database, or external credentials. |
| JavaScript behavior | All 17 Node tests passed. |
| Container installation | Built the supplied Python 3.12 Docker image from the restricted source-only build context. |
| Actual HTTP first use | Health check, initial login, forced password change, adding a doctor, raw upload, saving answers, confirming the first check, finalizing, reviewing, and downloading Excel passed in the running container. |
| Isolation | The HTTP smoke test used `--network none`, no host data mounts, a read-only root filesystem, and disposable in-memory database storage. Its container was removed afterward. |
| Dependency audit | `pip-audit -r requirements-dev.txt` reported no known vulnerabilities after updating affected dependencies. |
| Release guard | Checked all tracked files for private/generated artifacts, common credential patterns, machine-specific paths, and broken local Markdown links. |
| Private-value comparison | No original clinic names, seeded contacts, private email addresses, or configured secrets were found in the published source. |
| Git history | Fresh sanitized history, with public-handle author/committer names and GitHub noreply addresses. Gitleaks reported no leaks. |
| Docker Compose | Configuration validation passed. |

The existing working installation and its records were kept outside this Git repository. No production database, source workbook, report, backup, log, or recording is included. Tests generate fictional legacy Excel and modern Excel workbooks in memory; the demo generator creates ignored local examples on request.

## Reproduce the checks

```sh
python -m venv .venv
# Activate .venv for your shell, then:
python -m pip install -r requirements-dev.txt
python -m pip check
python -m pytest
node --test tests/progress_client.test.cjs
python scripts/check_release.py
python -m pip install pip-audit
python -m pip_audit -r requirements-dev.txt
```

The [CI workflow](.github/workflows/checks.yml) also runs the network-isolated container smoke test in [tests/smoke_http.py](tests/smoke_http.py). That script changes the test administrator password and creates demo records: run it only against a disposable empty server.

Gitleaks can scan the complete local history with `gitleaks git . --redact --log-opts=--all`. The included release guard is an additional artifact check, not a replacement for a dedicated secret scanner or manual review.

## Verification limits

- The Python suite emits one upstream deprecation warning because the Starlette test client still supports, but is moving away from, `httpx`. All assertions pass.
- No real WhatsApp delivery, external sender account, production proxy, or real clinic report was used. Operators must validate their input format and delivery setup separately.
- Security scans reflect the advisory data and scanner rules available at verification time; they are not a guarantee against undiscovered issues.
- GitHub-hosted workflow results are separate from these local checks and can be viewed in the repository's Actions tab after publication.

Dependency updates were checked against the upstream [FastAPI release notes](https://fastapi.tiangolo.com/release-notes/), [Starlette release notes](https://starlette.dev/release-notes/), and [cryptography changelog](https://cryptography.io/en/stable/changelog/), then verified by tests and a fresh dependency audit.
