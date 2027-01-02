"""Database-backed user authentication and opaque server-side session service.

Uses the ``public.users`` and ``public.user_sessions`` tables defined in Stage 1
(``database/migrations/001_user_customer_identity.sql``) and reuses the existing
PBKDF2-HMAC-SHA256 password hashing format (``<salt_hex>:<digest_hex>``,
600,000 iterations).

Security properties:
- Never auto-links accounts to ``public.customers`` by email.
- Always runs PBKDF2 verification (using a random dummy hash when the account is
  absent or hash is malformed) to reduce timing-based account enumeration.
- Stores ONLY SHA-256 hex digests of opaque random session tokens in PostgreSQL.
- Never logs raw emails, passwords, password hashes, session tokens, or hashes.
- Fails closed on inactive accounts, expired/revoked sessions, or invalid role /
  customer_id mappings.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError

from backend.auth.models import AuthenticatedUser
from backend.observability import emit, fingerprint
from database.config import engine


PBKDF2_ALGORITHM = "sha256"
PBKDF2_ITERATIONS = 600_000
PBKDF2_SALT_BYTES = 16
DEFAULT_SESSION_TTL_SECONDS = 3600
MAX_SESSION_TOKEN_LENGTH = 512


@dataclass(frozen=True)
class AuthLookupResult:
    """Outcome of a database-backed credential check."""

    user: AuthenticatedUser | None
    account_found: bool
    schema_available: bool = True


def normalize_email(raw_email: str) -> str:
    """Normalize an email address by trimming ASCII whitespace and lowercasing."""
    return (raw_email or "").strip(" \t\r\n").casefold()


def is_valid_normalized_email(email: str) -> bool:
    """Return True if ``email`` satisfies the ``public.users`` normalization rules."""
    return (
        isinstance(email, str)
        and 1 <= len(email) <= 254
        and email == email.lower()
        and not any(ch.isspace() for ch in email)
    )


def hash_password(password: str) -> str:
    """Hash a password using PBKDF2-HMAC-SHA256 matching ``dashboard_auth.py``."""
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a non-empty string")
    salt = secrets.token_bytes(PBKDF2_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        PBKDF2_ALGORITHM,
        password.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
    ).hex()
    return f"{salt.hex()}:{digest}"


# Random per-process dummy hash so unknown-email checks still pay PBKDF2 cost.
_DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify ``password`` against a ``<salt_hex>:<digest_hex>`` PBKDF2 hash."""
    if not isinstance(password, str) or not password or not isinstance(stored_hash, str):
        return False
    try:
        salt_hex, expected_hex = stored_hash.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        if len(salt) < 8 or not expected_hex:
            return False
        bytes.fromhex(expected_hex)
        actual_hex = hashlib.pbkdf2_hmac(
            PBKDF2_ALGORITHM,
            password.encode("utf-8"),
            salt,
            PBKDF2_ITERATIONS,
        ).hex()
        return hmac.compare_digest(actual_hex, expected_hex.lower())
    except (ValueError, TypeError):
        return False


def generate_session_token() -> str:
    """Generate a 256-bit opaque URL-safe token containing no ``.`` characters."""
    return secrets.token_urlsafe(32)


def hash_session_token(raw_token: str) -> str:
    """Return the lowercase 64-char SHA-256 hex digest stored in ``user_sessions``."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _is_valid_opaque_token(raw_token: str) -> bool:
    return (
        isinstance(raw_token, str)
        and 16 <= len(raw_token) <= MAX_SESSION_TOKEN_LENGTH
        and "." not in raw_token
    )


def _is_missing_auth_schema(error: Exception) -> bool:
    orig = getattr(error, "orig", None)
    pgcode = getattr(orig, "pgcode", None)
    if pgcode == "42P01":
        return True
    message = str(error).casefold()
    return (
        ("undefinedtable" in type(orig).__name__.casefold() if orig is not None else False)
        or ('relation "public.users" does not exist' in message)
        or ('relation "public.user_sessions" does not exist' in message)
        or ('relation "users" does not exist' in message)
        or ('relation "user_sessions" does not exist' in message)
    )


def _row_to_authenticated_user(row: dict[str, Any]) -> AuthenticatedUser | None:
    try:
        user_id = int(row["user_id"])
        customer_raw = row["customer_id"]
        customer_id = None if customer_raw is None else int(customer_raw)
        return AuthenticatedUser(
            user_id=user_id,
            email=str(row["email"]),
            role=str(row["role"]),  # type: ignore[arg-type]
            customer_id=customer_id,
        )
    except (KeyError, TypeError, ValueError):
        return None


def authenticate_user(email: str, password: str) -> AuthLookupResult:
    """Authenticate an account against ``public.users`` without auto-linking.

    Returns ``AuthLookupResult(user=None, account_found=True)`` for wrong password
    or inactive accounts so callers never fall back to legacy ``.env.auth`` login
    for a known database account.
    """
    normalized = normalize_email(email)
    if not is_valid_normalized_email(normalized) or not isinstance(password, str) or not password:
        verify_password(password or "invalid", _DUMMY_PASSWORD_HASH)
        return AuthLookupResult(user=None, account_found=False, schema_available=True)

    query = text("""
        SELECT user_id, email, password_hash, role, customer_id, is_active
        FROM public.users
        WHERE LOWER(btrim(email, E' \\t\\r\\n')) = :email
        LIMIT 1
    """)

    try:
        with engine.connect() as conn:
            row = conn.execute(query, {"email": normalized}).mappings().first()
    except ProgrammingError as error:
        if _is_missing_auth_schema(error):
            emit("auth.db.schema_missing", email_id=fingerprint(normalized))
            return AuthLookupResult(user=None, account_found=False, schema_available=False)
        emit("auth.db.error", email_id=fingerprint(normalized), error=type(error).__name__)
        raise
    except OperationalError as error:
        emit("auth.db.unavailable", email_id=fingerprint(normalized), error=type(error).__name__)
        return AuthLookupResult(user=None, account_found=False, schema_available=False)

    if row is None:
        # Constant-time defense against account enumeration.
        verify_password(password, _DUMMY_PASSWORD_HASH)
        return AuthLookupResult(user=None, account_found=False, schema_available=True)

    password_valid = verify_password(password, row["password_hash"])
    if not row["is_active"]:
        emit("auth.login.inactive", email_id=fingerprint(normalized))
        return AuthLookupResult(user=None, account_found=True, schema_available=True)

    if not password_valid:
        emit("auth.login.invalid_password", email_id=fingerprint(normalized))
        return AuthLookupResult(user=None, account_found=True, schema_available=True)

    user = _row_to_authenticated_user(dict(row))
    if user is None:
        emit("auth.login.invalid_mapping", email_id=fingerprint(normalized))
        return AuthLookupResult(user=None, account_found=True, schema_available=True)

    emit("auth.login.succeeded", user_id_hash=fingerprint(str(user.user_id)), role=user.role)
    return AuthLookupResult(user=user, account_found=True, schema_available=True)


def create_session(user_id: int, ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS) -> str:
    """Create a persistent server-side session and return the raw opaque token."""
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        raise ValueError("Database session requires a positive integer user_id")
    if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be a positive integer")

    raw_token = generate_session_token()
    session_hash = hash_session_token(raw_token)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=ttl_seconds)

    query = text("""
        INSERT INTO public.user_sessions (
            session_hash, user_id, created_at, last_seen_at, expires_at
        )
        VALUES (
            :session_hash, :user_id, :created_at, :last_seen_at, :expires_at
        )
    """)

    with engine.begin() as conn:
        conn.execute(
            query,
            {
                "session_hash": session_hash,
                "user_id": user_id,
                "created_at": now,
                "last_seen_at": now,
                "expires_at": expires_at,
            },
        )

    emit("auth.session.created", user_id_hash=fingerprint(str(user_id)))
    return raw_token


def resolve_session(raw_token: str) -> AuthenticatedUser | None:
    """Resolve an opaque session token to an active ``AuthenticatedUser`` or ``None``."""
    if not _is_valid_opaque_token(raw_token):
        return None

    session_hash = hash_session_token(raw_token)
    query = text("""
        SELECT u.user_id, u.email, u.role, u.customer_id, u.is_active,
               s.expires_at, s.revoked_at
        FROM public.user_sessions s
        JOIN public.users u ON u.user_id = s.user_id
        WHERE s.session_hash = :session_hash
          AND s.revoked_at IS NULL
          AND s.expires_at > :now
          AND u.is_active = TRUE
        LIMIT 1
    """)

    try:
        with engine.connect() as conn:
            row = conn.execute(
                query,
                {
                    "session_hash": session_hash,
                    "now": datetime.now(timezone.utc),
                },
            ).mappings().first()
    except (ProgrammingError, OperationalError) as error:
        if isinstance(error, ProgrammingError) and not _is_missing_auth_schema(error):
            emit("auth.session.db_error", error=type(error).__name__)
        return None

    if row is None:
        return None

    return _row_to_authenticated_user(dict(row))


def revoke_session(raw_token: str) -> bool:
    """Revoke an active database session server-side."""
    if not _is_valid_opaque_token(raw_token):
        return False

    session_hash = hash_session_token(raw_token)
    query = text("""
        UPDATE public.user_sessions
        SET revoked_at = :now
        WHERE session_hash = :session_hash
          AND revoked_at IS NULL
    """)

    try:
        with engine.begin() as conn:
            result = conn.execute(
                query,
                {
                    "session_hash": session_hash,
                    "now": datetime.now(timezone.utc),
                },
            )
    except (ProgrammingError, OperationalError) as error:
        if isinstance(error, ProgrammingError) and not _is_missing_auth_schema(error):
            emit("auth.session.revoke_error", error=type(error).__name__)
        return False

    revoked = bool(result.rowcount and result.rowcount > 0)
    if revoked:
        emit("auth.session.revoked")
    return revoked


def purge_expired_sessions() -> int:
    """Delete expired or revoked sessions (for maintenance jobs, not hot paths)."""
    query = text("""
        DELETE FROM public.user_sessions
        WHERE expires_at <= :now
           OR revoked_at IS NOT NULL
    """)
    with engine.begin() as conn:
        result = conn.execute(query, {"now": datetime.now(timezone.utc)})
    return int(result.rowcount or 0)
