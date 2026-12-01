from __future__ import annotations

import secrets
import time
from collections import defaultdict, deque

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import HTTPException, Request, status


_hasher = PasswordHasher()
_failures: dict[str, deque[float]] = defaultdict(deque)
LOGIN_WINDOW_SECONDS = 600
LOGIN_MAX_FAILURES = 5


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def validate_password(password: str) -> str | None:
    if len(password) < 10:
        return "Password must be at least 10 characters."
    if not any(c.isalpha() for c in password) or not any(c.isdigit() for c in password):
        return "Password must contain letters and numbers."
    return None


def login_is_limited(key: str) -> bool:
    now = time.time()
    bucket = _failures[key]
    while bucket and bucket[0] < now - LOGIN_WINDOW_SECONDS:
        bucket.popleft()
    return len(bucket) >= LOGIN_MAX_FAILURES


def record_login_failure(key: str) -> None:
    _failures[key].append(time.time())


def clear_login_failures(key: str) -> None:
    _failures.pop(key, None)


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


async def require_csrf(request: Request) -> None:
    expected = request.session.get("csrf")
    supplied = request.headers.get("X-CSRF-Token")
    if supplied is None:
        form = await request.form()
        supplied = form.get("csrf_token")
    if not expected or not supplied or not secrets.compare_digest(str(expected), str(supplied)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid CSRF token")

