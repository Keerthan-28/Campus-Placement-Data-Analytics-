import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError


_PASSWORD_HASHER = PasswordHasher(time_cost=2, memory_cost=19_456, parallelism=1)
_DUMMY_PASSWORD_HASH = _PASSWORD_HASHER.hash("not-a-real-campus-placement-password")
_COOKIE_SECURE_VALUE = os.getenv("AUTH_COOKIE_SECURE", "true").strip().lower()

if _COOKIE_SECURE_VALUE not in {"true", "false"}:
    raise RuntimeError("AUTH_COOKIE_SECURE must be 'true' or 'false'")

AUTH_COOKIE_SECURE = _COOKIE_SECURE_VALUE == "true"
AUTH_COOKIE_NAME = "campus_session"
AUTH_COOKIE_PATH = "/api"

try:
    SESSION_TTL_HOURS = int(os.getenv("AUTH_SESSION_TTL_HOURS", "12"))
except ValueError as error:
    raise RuntimeError("AUTH_SESSION_TTL_HOURS must be an integer") from error

if not 1 <= SESSION_TTL_HOURS <= 24:
    raise RuntimeError("AUTH_SESSION_TTL_HOURS must be between 1 and 24")


def hash_password(password: str) -> str:
    if not 12 <= len(password) <= 128:
        raise ValueError("Password must contain between 12 and 128 characters")
    return _PASSWORD_HASHER.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _PASSWORD_HASHER.verify(password_hash, password)
    except VerificationError:
        return False


def burn_password_verification_time(password: str) -> None:
    verify_password(password, _DUMMY_PASSWORD_HASH)


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_token_for_session(token: str) -> str:
    return hmac.new(
        token.encode("utf-8"),
        b"campus-placement-csrf-v1",
        hashlib.sha256,
    ).hexdigest()


def csrf_token_matches(token: str, submitted: str | None) -> bool:
    return submitted is not None and hmac.compare_digest(
        csrf_token_for_session(token), submitted
    )


def session_expiry() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=SESSION_TTL_HOURS)
