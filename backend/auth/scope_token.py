"""Short-lived HMAC-SHA256 signed scope tokens for MCP subprocess isolation.

Tokens are minted exclusively by the backend from an ``AuthenticatedUser`` and
verified inside MCP server subprocesses. The LLM never sees, generates, or
modifies these tokens.

Format: ``v1.<base64url_json>.<hmac_sha256_hex>``
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any

from backend.auth.models import AuthenticatedUser, UserRole


TOKEN_VERSION = "v1"
MIN_SECRET_LENGTH = 32
DEFAULT_SCOPE_TTL_SECONDS = 300
MAX_CLOCK_SKEW_SECONDS = 30


class ScopeTokenError(PermissionError):
    """Raised when an MCP scope token is missing, malformed, expired, or invalid."""


@dataclass(frozen=True)
class ScopedMCPIdentity:
    """Verified identity extracted from a signed MCP scope token."""

    user_id: int
    role: UserRole
    customer_id: int | None
    issued_at: int
    expires_at: int


def _resolve_secret(secret: str | None = None) -> bytes:
    raw = secret if secret is not None else os.getenv("NEXUS_MCP_SCOPE_SECRET", "")
    if not isinstance(raw, str) or len(raw.strip()) < MIN_SECRET_LENGTH:
        raise ScopeTokenError(
            "NEXUS_MCP_SCOPE_SECRET must be configured with at least 32 characters"
        )
    return raw.strip().encode("utf-8")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    if not encoded or not isinstance(encoded, str):
        raise ScopeTokenError("Malformed scope token segment")
    padding = "=" * ((4 - len(encoded) % 4) % 4)
    try:
        return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))
    except (binascii.Error, ValueError) as error:
        raise ScopeTokenError("Malformed base64url scope token payload") from error


def _sign(signing_input: str, secret_bytes: bytes) -> str:
    return hmac.new(
        secret_bytes,
        signing_input.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def mint_scope_token(
    user: AuthenticatedUser,
    *,
    ttl_seconds: int = DEFAULT_SCOPE_TTL_SECONDS,
    secret: str | None = None,
    now: int | None = None,
) -> str:
    """Mint a short-lived signed scope token for ``user``."""
    if not isinstance(user, AuthenticatedUser):
        raise ScopeTokenError("AuthenticatedUser instance is required")
    if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or ttl_seconds < 1:
        raise ScopeTokenError("ttl_seconds must be a positive integer")

    secret_bytes = _resolve_secret(secret)
    issued_at = int(time.time()) if now is None else int(now)
    expires_at = issued_at + ttl_seconds

    payload: dict[str, Any] = {
        "user_id": user.user_id,
        "role": user.role,
        "customer_id": user.customer_id,
        "iat": issued_at,
        "exp": expires_at,
        "jti": secrets.token_hex(8),
    }
    encoded_payload = _b64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signing_input = f"{TOKEN_VERSION}.{encoded_payload}"
    mac = _sign(signing_input, secret_bytes)
    return f"{signing_input}.{mac}"


def verify_scope_token(
    token: str | None,
    *,
    expected_role: UserRole | None = None,
    secret: str | None = None,
    now: int | None = None,
) -> ScopedMCPIdentity:
    """Verify signature, expiry, role, and identity invariants of a scope token."""
    if not isinstance(token, str) or not token.strip():
        raise ScopeTokenError("Missing MCP scope token")

    secret_bytes = _resolve_secret(secret)
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise ScopeTokenError("Malformed MCP scope token format")

    version, encoded_payload, provided_mac = parts
    if version != TOKEN_VERSION:
        raise ScopeTokenError("Unsupported MCP scope token version")

    expected_mac = _sign(f"{version}.{encoded_payload}", secret_bytes)
    if not hmac.compare_digest(provided_mac.lower(), expected_mac):
        raise ScopeTokenError("Invalid MCP scope token signature")

    try:
        payload = json.loads(_b64url_decode(encoded_payload).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ScopeTokenError("Invalid MCP scope token JSON payload") from error

    if not isinstance(payload, dict):
        raise ScopeTokenError("Invalid MCP scope token payload type")

    try:
        user_id = payload["user_id"]
        role = payload["role"]
        customer_id = payload["customer_id"]
        issued_at = payload["iat"]
        expires_at = payload["exp"]
    except KeyError as error:
        raise ScopeTokenError("Incomplete MCP scope token payload") from error

    if (
        not isinstance(user_id, int)
        or isinstance(user_id, bool)
        or not isinstance(issued_at, int)
        or isinstance(issued_at, bool)
        or not isinstance(expires_at, int)
        or isinstance(expires_at, bool)
    ):
        raise ScopeTokenError("Invalid numeric claim in MCP scope token")

    current_time = int(time.time()) if now is None else int(now)
    if issued_at > current_time + MAX_CLOCK_SKEW_SECONDS:
        raise ScopeTokenError("MCP scope token issued_at is in the future")
    if expires_at <= current_time:
        raise ScopeTokenError("MCP scope token has expired")

    if role not in ("ADMIN", "CUSTOMER"):
        raise ScopeTokenError("Invalid role in MCP scope token")

    if expected_role is not None and role != expected_role:
        raise ScopeTokenError(f"MCP scope token role {role!r} is not authorized for {expected_role!r}")

    if role == "CUSTOMER":
        if (
            user_id <= 0
            or not isinstance(customer_id, int)
            or isinstance(customer_id, bool)
            or customer_id <= 0
        ):
            raise ScopeTokenError("CUSTOMER scope token requires positive user_id and customer_id")
    else:
        if user_id < 0 or customer_id is not None:
            raise ScopeTokenError("ADMIN scope token must not carry customer_id")

    return ScopedMCPIdentity(
        user_id=user_id,
        role=role,
        customer_id=customer_id,
        issued_at=issued_at,
        expires_at=expires_at,
    )
