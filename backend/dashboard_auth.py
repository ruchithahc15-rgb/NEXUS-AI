"""Session authentication and FastAPI dependencies for NEXUS-AI.

Primary path (Stage 2):
- Database-backed authentication against ``public.users``.
- Opaque 256-bit random session cookie stored as SHA-256 hash in
  ``public.user_sessions`` (supports immediate server-side logout revocation,
  expiry, and account deactivation cut-off).

Transitional fallback (preserved until Stage 1 migration is applied and verified):
- Existing ``.env.auth`` single-admin HMAC-signed cookie
  (``NEXUS_LOGIN_USER``, ``NEXUS_LOGIN_PASSWORD_HASH``, ``NEXUS_SESSION_SECRET``).
- Never used to bypass a known inactive or wrong-password database account.

Notes:
- Token formats are disjoint: opaque DB tokens contain no ``.`` while legacy
  HMAC tokens contain two ``.`` characters (``expiry.nonce.mac``).
- Login rate limiting below is in-memory (single-process only). Multi-replica
  deployments should enforce rate limiting at a shared store or API gateway.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from collections import deque
from pathlib import Path

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.auth.models import AuthenticatedUser, require_customer_id
from backend.observability import emit
from backend.services import auth_service
from backend.settings import runtime_settings


router = APIRouter(prefix="/auth", tags=["Authentication"])
load_dotenv(Path(__file__).resolve().parents[1] / ".env.auth", override=False)

COOKIE = "nexus_session"
TTL = runtime_settings.NEXUS_SESSION_TTL_SECONDS
_MAX_RATE_LIMIT_KEYS = 10_000

_rate_limit_lock = threading.Lock()
_login_attempts: dict[tuple[str, str], deque[float]] = {}


def configured() -> bool:
    """Return True when legacy ``.env.auth`` admin credentials are configured."""
    return all(
        os.getenv(key)
        for key in ("NEXUS_LOGIN_USER", "NEXUS_LOGIN_PASSWORD_HASH", "NEXUS_SESSION_SECRET")
    ) and len(os.getenv("NEXUS_SESSION_SECRET", "")) >= 32


def signature(value: str) -> str:
    """Compute HMAC-SHA256 signature for legacy ``.env.auth`` session tokens."""
    return hmac.new(
        os.environ["NEXUS_SESSION_SECRET"].encode("utf-8"),
        value.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _session_ttl() -> int:
    return int(runtime_settings.NEXUS_SESSION_TTL_SECONDS)


def _cookie_secure(request: Request) -> bool:
    if runtime_settings.NEXUS_COOKIE_SECURE is not None:
        return bool(runtime_settings.NEXUS_COOKIE_SECURE)
    return runtime_settings.NEXUS_ENV == "production" or request.url.scheme == "https"


def _allowed_origins(request: Request) -> set[str]:
    origins = {str(request.base_url).rstrip("/")}
    configured_origins = runtime_settings.NEXUS_ALLOWED_ORIGINS or os.getenv("NEXUS_ALLOWED_ORIGINS", "")
    for raw in configured_origins.split(","):
        cleaned = raw.strip().rstrip("/")
        if cleaned:
            origins.add(cleaned)
    return origins


def _validate_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") not in _allowed_origins(request):
        emit("auth.origin_rejected")
        raise HTTPException(status_code=403, detail="Invalid origin")


def _set_no_cache_headers(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Cookie"


def _set_session_cookie(request: Request, response: Response, token: str, ttl: int) -> None:
    response.set_cookie(
        COOKIE,
        token,
        max_age=ttl,
        httponly=True,
        secure=_cookie_secure(request),
        samesite="strict",
        path="/",
    )


def _clear_session_cookie(request: Request, response: Response) -> None:
    response.delete_cookie(
        COOKIE,
        path="/",
        httponly=True,
        secure=_cookie_secure(request),
        samesite="strict",
    )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client and request.client.host else "unknown"


def _prune_attempts(bucket: deque[float], cutoff: float) -> None:
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()


def _check_login_rate_limit(key: tuple[str, str]) -> None:
    max_attempts = int(runtime_settings.NEXUS_LOGIN_RATE_LIMIT_MAX_ATTEMPTS)
    window = int(runtime_settings.NEXUS_LOGIN_RATE_LIMIT_WINDOW_SECONDS)
    now = time.monotonic()
    cutoff = now - window
    with _rate_limit_lock:
        bucket = _login_attempts.get(key)
        if bucket is None:
            return
        _prune_attempts(bucket, cutoff)
        if not bucket:
            _login_attempts.pop(key, None)
            return
        if len(bucket) >= max_attempts:
            retry_after = max(1, int(window - (now - bucket[0])))
            emit("auth.login.rate_limited")
            raise HTTPException(
                status_code=429,
                detail="Too many sign-in attempts. Please try again later.",
                headers={"Retry-After": str(retry_after)},
            )


def _record_login_failure(key: tuple[str, str]) -> None:
    window = int(runtime_settings.NEXUS_LOGIN_RATE_LIMIT_WINDOW_SECONDS)
    now = time.monotonic()
    cutoff = now - window
    with _rate_limit_lock:
        if key not in _login_attempts and len(_login_attempts) >= _MAX_RATE_LIMIT_KEYS:
            # Drop expired buckets first, then evict oldest key if still full.
            expired_keys = [
                k for k, v in _login_attempts.items()
                if (not v or v[-1] <= cutoff)
            ]
            for stale_key in expired_keys:
                _login_attempts.pop(stale_key, None)
            while len(_login_attempts) >= _MAX_RATE_LIMIT_KEYS:
                _login_attempts.pop(next(iter(_login_attempts)))
        bucket = _login_attempts.setdefault(key, deque())
        _prune_attempts(bucket, cutoff)
        bucket.append(now)


def _clear_login_failures(key: tuple[str, str]) -> None:
    with _rate_limit_lock:
        _login_attempts.pop(key, None)


def reset_login_rate_limits() -> None:
    """Clear in-memory login rate-limit buckets (for tests)."""
    with _rate_limit_lock:
        _login_attempts.clear()


def _legacy_admin_user() -> AuthenticatedUser | None:
    if not configured():
        return None
    normalized = auth_service.normalize_email(os.environ["NEXUS_LOGIN_USER"])
    if not auth_service.is_valid_normalized_email(normalized):
        return None
    return AuthenticatedUser(
        user_id=0,
        email=normalized,
        role="ADMIN",
        customer_id=None,
    )


def _verify_legacy_credentials(normalized_email: str, password: str) -> AuthenticatedUser | None:
    if not configured():
        return None
    expected_email = auth_service.normalize_email(os.environ["NEXUS_LOGIN_USER"])
    password_ok = auth_service.verify_password(password, os.environ["NEXUS_LOGIN_PASSWORD_HASH"])
    email_ok = hmac.compare_digest(normalized_email, expected_email)
    if not (password_ok & email_ok):
        return None
    return _legacy_admin_user()


def _resolve_legacy_cookie(token: str) -> AuthenticatedUser | None:
    if not configured():
        return None
    try:
        expiry, nonce, mac = token.split(".")
        if int(expiry) <= time.time():
            return None
        if not hmac.compare_digest(signature(f"{expiry}.{nonce}"), mac):
            return None
    except (ValueError, TypeError):
        return None
    return _legacy_admin_user()


def get_authenticated_user(request: Request) -> AuthenticatedUser | None:
    """Resolve and cache the trusted ``AuthenticatedUser`` for ``request``."""
    if getattr(request.state, "_nexus_auth_resolved", False):
        return getattr(request.state, "user", None)

    token = request.cookies.get(COOKIE, "")
    user: AuthenticatedUser | None = None
    if token:
        if "." in token:
            user = _resolve_legacy_cookie(token)
        else:
            user = auth_service.resolve_session(token)

    request.state.user = user
    request.state._nexus_auth_resolved = True
    return user


def authenticated(request: Request) -> bool:
    """Boolean wrapper kept for backward compatibility with middleware/tests."""
    return get_authenticated_user(request) is not None


def get_current_user(request: Request) -> AuthenticatedUser:
    """FastAPI dependency returning the authenticated user or raising ``401``."""
    user = get_authenticated_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def require_admin(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    """FastAPI dependency requiring an authenticated ``ADMIN`` user."""
    if user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user


def require_customer(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    """FastAPI dependency requiring an authenticated ``CUSTOMER`` with ``customer_id``."""
    try:
        require_customer_id(user)
    except PermissionError as error:
        raise HTTPException(status_code=403, detail="Customer account required") from error
    return user


FORBIDDEN_IDENTITY_QUERY_PARAMS = frozenset({
    "customer_id", "user_id", "email", "customer_email", "role", "account_id",
})


def reject_identity_query_params(request: Request) -> None:
    """Reject client-supplied identity parameters in query strings."""
    supplied = sorted(
        key for key in request.query_params.keys()
        if key.casefold() in FORBIDDEN_IDENTITY_QUERY_PARAMS
    )
    if supplied:
        emit("auth.identity_param_rejected")
        raise HTTPException(
            status_code=422,
            detail="Identity parameters cannot be supplied by the client",
        )


class LoginRequest(BaseModel):
    """Strict login payload. Extra identity fields (role, customer_id, user_id) are rejected."""

    model_config = ConfigDict(extra="forbid")

    email: str | None = Field(default=None, max_length=254)
    username: str | None = Field(default=None, max_length=254)
    password: str = Field(min_length=1, max_length=1024)

    @model_validator(mode="after")
    def validate_identifier(self) -> "LoginRequest":
        email_val = auth_service.normalize_email(self.email) if self.email is not None else None
        username_val = auth_service.normalize_email(self.username) if self.username is not None else None
        if not email_val and not username_val:
            raise ValueError("Email is required")
        if email_val and username_val and email_val != username_val:
            raise ValueError("Conflicting email and username values")
        identifier = email_val or username_val or ""
        if not auth_service.is_valid_normalized_email(identifier):
            raise ValueError("Invalid email format")
        self.email = identifier
        return self


@router.post("/login")
def login(data: LoginRequest, request: Request, response: Response):
    _validate_origin(request)
    _set_no_cache_headers(response)

    normalized_email = data.email or ""
    rate_key = (_client_ip(request), normalized_email)
    _check_login_rate_limit(rate_key)

    result = auth_service.authenticate_user(normalized_email, data.password)

    # 1. Database-backed account authenticated.
    if result.user is not None:
        ttl = _session_ttl()
        token = auth_service.create_session(result.user.user_id, ttl_seconds=ttl)
        _clear_login_failures(rate_key)
        _set_session_cookie(request, response, token, ttl)
        return {"status": "authenticated", "user": result.user.public_dict()}

    # 2. Known database account failed (wrong password, inactive, or invalid mapping).
    #    NEVER fall back to legacy .env.auth for a known DB account.
    if result.account_found:
        _record_login_failure(rate_key)
        raise HTTPException(status_code=401, detail="Invalid login")

    # 3. Transitional legacy .env.auth ADMIN fallback (only when no DB account matched).
    if configured():
        legacy_user = _verify_legacy_credentials(normalized_email, data.password)
        if legacy_user is None:
            _record_login_failure(rate_key)
            raise HTTPException(status_code=401, detail="Invalid login")
        ttl = _session_ttl()
        value = f"{int(time.time()) + ttl}.{secrets.token_hex(16)}"
        _clear_login_failures(rate_key)
        _set_session_cookie(request, response, f"{value}.{signature(value)}", ttl)
        emit("auth.login.legacy_admin_succeeded")
        return {"status": "authenticated", "user": legacy_user.public_dict()}

    # 4. Neither DB auth schema nor legacy .env.auth is available.
    if not result.schema_available:
        raise HTTPException(status_code=503, detail="Sign-in is not configured")

    _record_login_failure(rate_key)
    raise HTTPException(status_code=401, detail="Invalid login")


@router.post("/logout")
def logout(request: Request, response: Response):
    _validate_origin(request)
    _set_no_cache_headers(response)
    token = request.cookies.get(COOKIE, "")
    if token and "." not in token:
        auth_service.revoke_session(token)
    _clear_session_cookie(request, response)
    return {"status": "signed_out"}


@router.get("/me")
def get_me(response: Response, user: AuthenticatedUser = Depends(get_current_user)):
    """Return the currently authenticated user's safe identity metadata."""
    _set_no_cache_headers(response)
    return user.public_dict()
