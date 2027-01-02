"""Immutable authenticated identity model resolved strictly by the backend."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal


UserRole = Literal["ADMIN", "CUSTOMER"]


def _is_valid_email(value: str) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 254
        and value == value.lower()
        and not any(ch.isspace() for ch in value)
    )


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


@dataclass(frozen=True)
class AuthenticatedUser:
    """Trusted user identity resolved from server-side authentication state.

    ``user_id == 0`` is reserved exclusively for the transitional ``.env.auth``
    ADMIN fallback when the database authentication tables are not yet migrated.
    All database-backed users have ``user_id > 0``.
    """

    user_id: int
    email: str
    role: UserRole
    customer_id: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.user_id, int) or isinstance(self.user_id, bool) or self.user_id < 0:
            raise ValueError("user_id must be a non-negative integer")
        if not _is_valid_email(self.email):
            raise ValueError("email must be a non-empty lowercase address without whitespace")
        if self.role not in ("ADMIN", "CUSTOMER"):
            raise ValueError("role must be 'ADMIN' or 'CUSTOMER'")
        if self.role == "CUSTOMER":
            if self.user_id == 0:
                raise ValueError("CUSTOMER accounts must be database-backed")
            if not _is_positive_int(self.customer_id):
                raise ValueError("CUSTOMER accounts require a positive integer customer_id")
        else:
            if self.customer_id is not None:
                raise ValueError("ADMIN accounts must not carry a customer_id")

    def public_dict(self) -> dict[str, int | str | None]:
        """Return safe identity metadata for API responses (no secrets/hashes)."""
        return {
            "user_id": self.user_id,
            "email": self.email,
            "role": self.role,
            "customer_id": self.customer_id,
        }


def require_customer_id(user: AuthenticatedUser) -> int:
    """Return the authenticated customer's ID or fail closed."""
    if user.role != "CUSTOMER" or not _is_positive_int(user.customer_id):
        raise PermissionError("Authenticated CUSTOMER identity with valid customer_id is required")
    return user.customer_id
