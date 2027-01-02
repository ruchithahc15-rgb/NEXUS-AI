"""Admin CLI for controlled user-to-customer identity provisioning in NEXUS-AI.

Creates ADMIN or CUSTOMER accounts in ``public.users`` without automatic
email-based customer linking. Reuses PBKDF2-HMAC-SHA256 password hashing.

Usage (interactive):
    python -m scripts.provision_user --role CUSTOMER --customer-id 1 --email customer1@example.com
    python -m scripts.provision_user --role ADMIN --email admin@example.com
"""

from __future__ import annotations

import argparse
import getpass
import sys
from typing import Literal

from sqlalchemy import text

from backend.auth.models import AuthenticatedUser
from backend.services import auth_service
from database.config import engine


MIN_PASSWORD_LENGTH = 12


def provision_user_account(
    *,
    email: str,
    password: str,
    role: Literal["ADMIN", "CUSTOMER"],
    customer_id: int | None = None,
    allow_email_mismatch: bool = False,
    db_engine=None,
) -> AuthenticatedUser:
    """Provision an ADMIN or CUSTOMER user explicitly in ``public.users``."""
    normalized_email = auth_service.normalize_email(email)
    if not auth_service.is_valid_normalized_email(normalized_email):
        raise ValueError("Invalid email address.")
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(
            f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
        )
    if role not in ("ADMIN", "CUSTOMER"):
        raise ValueError("Role must be 'ADMIN' or 'CUSTOMER'.")

    if role == "ADMIN":
        if customer_id is not None:
            raise ValueError("ADMIN accounts must not be linked to a customer_id.")
    else:
        if (
            not isinstance(customer_id, int)
            or isinstance(customer_id, bool)
            or customer_id <= 0
        ):
            raise ValueError("CUSTOMER accounts require a positive integer customer_id.")

    target_engine = db_engine or engine
    password_hash = auth_service.hash_password(password)

    with target_engine.begin() as conn:
        if role == "CUSTOMER":
            cust_row = conn.execute(
                text("""
                    SELECT customer_id, full_name, email
                    FROM public.customers
                    WHERE customer_id = :customer_id
                    LIMIT 1
                """),
                {"customer_id": customer_id},
            ).mappings().first()
            if cust_row is None:
                raise LookupError(f"Customer ID {customer_id} does not exist.")
            cust_email = auth_service.normalize_email(str(cust_row["email"]))
            if cust_email != normalized_email and not allow_email_mismatch:
                raise ValueError(
                    "Login email does not match customers.email for the selected customer_id. "
                    "Pass allow_email_mismatch=True (or --allow-email-mismatch) to confirm."
                )

        existing = conn.execute(
            text("""
                SELECT user_id
                FROM public.users
                WHERE LOWER(btrim(email, E' \\t\\r\\n')) = :email
                LIMIT 1
            """),
            {"email": normalized_email},
        ).mappings().first()
        if existing is not None:
            raise ValueError("An account with this email already exists.")

        if role == "CUSTOMER":
            linked = conn.execute(
                text("""
                    SELECT user_id
                    FROM public.users
                    WHERE customer_id = :customer_id
                    LIMIT 1
                """),
                {"customer_id": customer_id},
            ).mappings().first()
            if linked is not None:
                raise ValueError(
                    f"Customer ID {customer_id} is already mapped to an existing user."
                )

        created = conn.execute(
            text("""
                INSERT INTO public.users (email, password_hash, role, customer_id, is_active)
                VALUES (:email, :password_hash, :role, :customer_id, TRUE)
                RETURNING user_id, email, role, customer_id
            """),
            {
                "email": normalized_email,
                "password_hash": password_hash,
                "role": role,
                "customer_id": customer_id,
            },
        ).mappings().first()

    return AuthenticatedUser(
        user_id=int(created["user_id"]),
        email=str(created["email"]),
        role=str(created["role"]),  # type: ignore[arg-type]
        customer_id=None if created["customer_id"] is None else int(created["customer_id"]),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Provision an ADMIN or CUSTOMER account in NEXUS-AI."
    )
    parser.add_argument("--role", choices=("ADMIN", "CUSTOMER"), required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--customer-id", type=int, default=None)
    parser.add_argument("--allow-email-mismatch", action="store_true")
    args = parser.parse_args(argv)

    password = getpass.getpass(f"Password (at least {MIN_PASSWORD_LENGTH} characters): ")
    confirm = getpass.getpass("Confirm password: ")
    if password != confirm:
        print("Error: Passwords do not match.", file=sys.stderr)
        return 1

    try:
        user = provision_user_account(
            email=args.email,
            password=password,
            role=args.role,
            customer_id=args.customer_id,
            allow_email_mismatch=args.allow_email_mismatch,
        )
    except Exception as error:
        print(f"Provisioning failed: {error}", file=sys.stderr)
        return 1

    print(
        f"Provisioned user_id={user.user_id} role={user.role} customer_id={user.customer_id}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
