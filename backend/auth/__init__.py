"""Authentication identity models and scope tokens for NEXUS-AI."""

from backend.auth.models import AuthenticatedUser, UserRole, require_customer_id
from backend.auth.scope_token import (
    ScopedMCPIdentity,
    ScopeTokenError,
    mint_scope_token,
    verify_scope_token,
)

__all__ = [
    "AuthenticatedUser",
    "ScopedMCPIdentity",
    "ScopeTokenError",
    "UserRole",
    "mint_scope_token",
    "require_customer_id",
    "verify_scope_token",
]
