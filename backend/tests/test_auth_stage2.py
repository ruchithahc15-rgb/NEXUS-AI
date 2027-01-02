"""Comprehensive Stage 2 tests for DB-backed auth, sessions, cookies and dependencies.

Uses an isolated in-memory fake DB engine so the live PostgreSQL database is
never modified and Stage 1 migration SQL is never executed.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import ProgrammingError

from backend import dashboard_auth
from backend.auth import AuthenticatedUser, require_customer_id
from backend.main import app as nexus_app
from backend.services import auth_service
from backend.settings import runtime_settings


# ---------------------------------------------------------------------------
# In-memory fake DB engine mirroring public.users and public.user_sessions
# ---------------------------------------------------------------------------


@dataclass
class FakeUserRow:
    user_id: int
    email: str
    password_hash: str
    role: str
    customer_id: int | None
    is_active: bool = True


@dataclass
class FakeSessionRow:
    session_hash: str
    user_id: int
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None


class FakeMappingsResult:
    def __init__(self, row: dict[str, Any] | None, rowcount: int = 0) -> None:
        self._row = row
        self.rowcount = rowcount

    def mappings(self) -> "FakeMappingsResult":
        return self

    def first(self) -> dict[str, Any] | None:
        return self._row


class FakeAuthDatabase:
    def __init__(self) -> None:
        self.users: dict[int, FakeUserRow] = {}
        self.sessions: dict[str, FakeSessionRow] = {}
        self.missing_schema: bool = False

    def add_user(
        self,
        *,
        user_id: int,
        email: str,
        password: str,
        role: str,
        customer_id: int | None,
        is_active: bool = True,
    ) -> FakeUserRow:
        row = FakeUserRow(
            user_id=user_id,
            email=email,
            password_hash=auth_service.hash_password(password),
            role=role,
            customer_id=customer_id,
            is_active=is_active,
        )
        self.users[user_id] = row
        return row

    def engine(self):
        db = self

        class FakeConnection:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def execute(self, query, params: dict[str, Any] | None = None):
                sql = str(query)
                params = params or {}

                if db.missing_schema:
                    orig = type("UndefinedTable", (Exception,), {"pgcode": "42P01"})(
                        'relation "public.users" does not exist'
                    )
                    raise ProgrammingError(sql, params, orig)

                if "FROM public.users" in sql and "user_sessions" not in sql:
                    target = params["email"]
                    for u in db.users.values():
                        if u.email.strip(" \t\r\n").casefold() == target:
                            return FakeMappingsResult(
                                {
                                    "user_id": u.user_id,
                                    "email": u.email,
                                    "password_hash": u.password_hash,
                                    "role": u.role,
                                    "customer_id": u.customer_id,
                                    "is_active": u.is_active,
                                }
                            )
                    return FakeMappingsResult(None)

                if "INSERT INTO public.user_sessions" in sql:
                    h = params["session_hash"]
                    db.sessions[h] = FakeSessionRow(
                        session_hash=h,
                        user_id=params["user_id"],
                        created_at=params["created_at"],
                        last_seen_at=params["last_seen_at"],
                        expires_at=params["expires_at"],
                    )
                    return FakeMappingsResult(None, rowcount=1)

                if "FROM public.user_sessions s" in sql:
                    h = params["session_hash"]
                    now = params["now"]
                    s = db.sessions.get(h)
                    if s is None or s.revoked_at is not None or s.expires_at <= now:
                        return FakeMappingsResult(None)
                    u = db.users.get(s.user_id)
                    if u is None or not u.is_active:
                        return FakeMappingsResult(None)
                    return FakeMappingsResult(
                        {
                            "user_id": u.user_id,
                            "email": u.email,
                            "role": u.role,
                            "customer_id": u.customer_id,
                            "is_active": u.is_active,
                            "expires_at": s.expires_at,
                            "revoked_at": s.revoked_at,
                        }
                    )

                if "UPDATE public.user_sessions" in sql:
                    h = params["session_hash"]
                    s = db.sessions.get(h)
                    if s is None or s.revoked_at is not None:
                        return FakeMappingsResult(None, rowcount=0)
                    s.revoked_at = params["now"]
                    return FakeMappingsResult(None, rowcount=1)

                if "DELETE FROM public.user_sessions" in sql:
                    now = params["now"]
                    to_delete = [
                        h for h, s in db.sessions.items()
                        if s.expires_at <= now or s.revoked_at is not None
                    ]
                    for h in to_delete:
                        db.sessions.pop(h, None)
                    return FakeMappingsResult(None, rowcount=len(to_delete))

                raise AssertionError(f"Unexpected SQL in FakeAuthDatabase: {sql}")

        class FakeEngine:
            def connect(self):
                return FakeConnection()

            def begin(self):
                return FakeConnection()

        return FakeEngine()


@pytest.fixture
def fake_db(monkeypatch):
    db = FakeAuthDatabase()
    monkeypatch.setattr(auth_service, "engine", db.engine())
    dashboard_auth.reset_login_rate_limits()
    # Ensure legacy env auth doesn't leak in from host env.
    for key in ("NEXUS_LOGIN_USER", "NEXUS_LOGIN_PASSWORD_HASH", "NEXUS_SESSION_SECRET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(runtime_settings, "NEXUS_COOKIE_SECURE", None)
    monkeypatch.setattr(runtime_settings, "NEXUS_ENV", "testing")
    monkeypatch.setattr(runtime_settings, "NEXUS_LOGIN_RATE_LIMIT_MAX_ATTEMPTS", 5)
    monkeypatch.setattr(runtime_settings, "NEXUS_LOGIN_RATE_LIMIT_WINDOW_SECONDS", 300)
    monkeypatch.setattr(runtime_settings, "NEXUS_SESSION_TTL_SECONDS", 3600)
    yield db
    dashboard_auth.reset_login_rate_limits()


@pytest.fixture
def role_test_app():
    test_app = FastAPI()
    test_app.include_router(dashboard_auth.router)

    @test_app.get("/probe/me")
    def probe_me(user: AuthenticatedUser = Depends(dashboard_auth.get_current_user)):
        return user.public_dict()

    @test_app.get("/probe/admin")
    def probe_admin(user: AuthenticatedUser = Depends(dashboard_auth.require_admin)):
        return {"ok": True, "role": user.role}

    @test_app.get("/probe/customer")
    def probe_customer(user: AuthenticatedUser = Depends(dashboard_auth.require_customer)):
        return {"ok": True, "customer_id": require_customer_id(user)}

    return test_app


# ---------------------------------------------------------------------------
# Unit tests: AuthenticatedUser & PBKDF2 hashing
# ---------------------------------------------------------------------------


def test_authenticated_user_invariants():
    admin = AuthenticatedUser(user_id=1, email="admin@example.com", role="ADMIN", customer_id=None)
    assert admin.public_dict() == {
        "user_id": 1,
        "email": "admin@example.com",
        "role": "ADMIN",
        "customer_id": None,
    }
    with pytest.raises(PermissionError):
        require_customer_id(admin)

    customer = AuthenticatedUser(user_id=2, email="cust@example.com", role="CUSTOMER", customer_id=42)
    assert require_customer_id(customer) == 42

    with pytest.raises(ValueError):
        AuthenticatedUser(user_id=3, email="bad@example.com", role="ADMIN", customer_id=42)
    with pytest.raises(ValueError):
        AuthenticatedUser(user_id=4, email="bad@example.com", role="CUSTOMER", customer_id=None)
    with pytest.raises(ValueError):
        AuthenticatedUser(user_id=0, email="bad@example.com", role="CUSTOMER", customer_id=42)
    with pytest.raises(ValueError):
        AuthenticatedUser(user_id=5, email="Upper@example.com", role="ADMIN", customer_id=None)
    with pytest.raises(ValueError):
        AuthenticatedUser(user_id=6, email="bad space@example.com", role="ADMIN", customer_id=None)
    with pytest.raises(ValueError):
        AuthenticatedUser(user_id=7, email="bad@example.com", role="SUPERUSER", customer_id=None)  # type: ignore[arg-type]


def test_pbkdf2_hash_and_verify():
    h1 = auth_service.hash_password("correct-horse-battery-staple")
    h2 = auth_service.hash_password("correct-horse-battery-staple")
    assert h1 != h2  # Unique random salts
    assert auth_service.verify_password("correct-horse-battery-staple", h1) is True
    assert auth_service.verify_password("wrong-password", h1) is False
    assert auth_service.verify_password("", h1) is False
    assert auth_service.verify_password("secret", "malformed-hash") is False
    assert auth_service.verify_password("secret", "00:00") is False


def test_unknown_email_runs_dummy_pbkdf2_check(fake_db, monkeypatch):
    calls: list[str] = []
    real_verify = auth_service.verify_password

    def spy_verify(password: str, stored_hash: str) -> bool:
        calls.append(stored_hash)
        return real_verify(password, stored_hash)

    monkeypatch.setattr(auth_service, "verify_password", spy_verify)
    result = auth_service.authenticate_user("nobody@example.com", "any-password")
    assert result.user is None
    assert result.account_found is False
    assert calls == [auth_service._DUMMY_PASSWORD_HASH]


# ---------------------------------------------------------------------------
# End-to-end DB-backed auth flows
# ---------------------------------------------------------------------------


def test_valid_customer_login_cookie_me_and_logout_revocation(fake_db, role_test_app):
    fake_db.add_user(
        user_id=10,
        email="alice@example.com",
        password="strong-customer-password",
        role="CUSTOMER",
        customer_id=101,
    )
    # Use isolated app without conftest autouse auth bypass interfering with /auth/me.
    with TestClient(role_test_app) as client:
        assert client.get("/auth/me").status_code == 401

        login_resp = client.post(
            "/auth/login",
            json={"email": "  Alice@Example.com  ", "password": "strong-customer-password"},
        )
        assert login_resp.status_code == 200
        assert login_resp.headers["cache-control"] == "no-store"
        assert login_resp.headers["vary"] == "Cookie"

        body = login_resp.json()
        assert body == {
            "status": "authenticated",
            "user": {
                "user_id": 10,
                "email": "alice@example.com",
                "role": "CUSTOMER",
                "customer_id": 101,
            },
        }
        assert "password_hash" not in login_resp.text

        raw_cookie = login_resp.cookies.get(dashboard_auth.COOKIE)
        assert raw_cookie and "." not in raw_cookie
        assert raw_cookie not in login_resp.text

        set_cookie_header = login_resp.headers["set-cookie"].lower()
        assert "httponly" in set_cookie_header
        assert "samesite=strict" in set_cookie_header

        # Only SHA-256 hash is persisted in user_sessions (never raw token).
        assert raw_cookie not in fake_db.sessions
        expected_hash = hashlib.sha256(raw_cookie.encode("utf-8")).hexdigest()
        assert expected_hash in fake_db.sessions

        me_resp = client.get("/auth/me")
        assert me_resp.status_code == 200
        assert me_resp.json() == body["user"]
        assert me_resp.headers["cache-control"] == "no-store"

        # Role dependency enforcement on test probe routes.
        assert client.get("/probe/customer").status_code == 200
        assert client.get("/probe/customer").json() == {"ok": True, "customer_id": 101}
        assert client.get("/probe/admin").status_code == 403

        # Logout revokes session server-side; replaying cookie must fail with 401.
        logout_resp = client.post("/auth/logout")
        assert logout_resp.status_code == 200
        assert fake_db.sessions[expected_hash].revoked_at is not None

        replay = client.get("/auth/me", cookies={dashboard_auth.COOKIE: raw_cookie})
        assert replay.status_code == 401


def test_valid_admin_login_and_role_dependencies(fake_db, role_test_app):
    fake_db.add_user(
        user_id=1,
        email="admin@example.com",
        password="strong-admin-password",
        role="ADMIN",
        customer_id=None,
    )
    with TestClient(role_test_app) as client:
        resp = client.post(
            "/auth/login",
            json={"email": "admin@example.com", "password": "strong-admin-password"},
        )
        assert resp.status_code == 200
        assert resp.json()["user"] == {
            "user_id": 1,
            "email": "admin@example.com",
            "role": "ADMIN",
            "customer_id": None,
        }
        assert client.get("/probe/admin").status_code == 200
        assert client.get("/probe/customer").status_code == 403


def test_login_rejects_client_supplied_identity_fields(fake_db, role_test_app):
    fake_db.add_user(
        user_id=10,
        email="alice@example.com",
        password="strong-customer-password",
        role="CUSTOMER",
        customer_id=101,
    )
    with TestClient(role_test_app) as client:
        for extra in (
            {"role": "ADMIN"},
            {"customer_id": 999},
            {"user_id": 1},
            {"is_active": True},
        ):
            resp = client.post(
                "/auth/login",
                json={"email": "alice@example.com", "password": "strong-customer-password", **extra},
            )
            assert resp.status_code == 422


def test_invalid_credentials_expired_revoked_and_inactive_accounts(fake_db, role_test_app):
    active_user = fake_db.add_user(
        user_id=11,
        email="bob@example.com",
        password="bob-correct-password",
        role="CUSTOMER",
        customer_id=202,
    )
    fake_db.add_user(
        user_id=12,
        email="inactive@example.com",
        password="inactive-password",
        role="CUSTOMER",
        customer_id=203,
        is_active=False,
    )

    with TestClient(role_test_app) as client:
        # Wrong password.
        assert client.post(
            "/auth/login",
            json={"email": "bob@example.com", "password": "wrong"},
        ).status_code == 401

        # Unknown email (must not auto-link).
        assert client.post(
            "/auth/login",
            json={"email": "customer1@example.com", "password": "any-password"},
        ).status_code == 401

        # Inactive account cannot sign in.
        assert client.post(
            "/auth/login",
            json={"email": "inactive@example.com", "password": "inactive-password"},
        ).status_code == 401

        # Sign in as Bob, then test expiry.
        resp = client.post(
            "/auth/login",
            json={"email": "bob@example.com", "password": "bob-correct-password"},
        )
        assert resp.status_code == 200
        token = resp.cookies[dashboard_auth.COOKIE]
        token_hash = auth_service.hash_session_token(token)

        # Expired session rejected.
        fake_db.sessions[token_hash].expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert client.get("/auth/me", cookies={dashboard_auth.COOKIE: token}).status_code == 401

        # Restore expiry, then mark revoked -> rejected.
        fake_db.sessions[token_hash].expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        fake_db.sessions[token_hash].revoked_at = datetime.now(timezone.utc)
        assert client.get("/auth/me", cookies={dashboard_auth.COOKIE: token}).status_code == 401

        # Restore session, then deactivate user -> immediately rejected.
        fake_db.sessions[token_hash].revoked_at = None
        assert client.get("/auth/me", cookies={dashboard_auth.COOKIE: token}).status_code == 200
        active_user.is_active = False
        assert client.get("/auth/me", cookies={dashboard_auth.COOKIE: token}).status_code == 401

        # Tampered opaque token rejected.
        assert client.get("/auth/me", cookies={dashboard_auth.COOKIE: token[:-1] + ("A" if token[-1] != "A" else "B")}).status_code == 401


def test_inactive_db_account_never_falls_back_to_legacy_env_auth(fake_db, role_test_app, monkeypatch):
    monkeypatch.setenv("NEXUS_LOGIN_USER", "admin@example.com")
    monkeypatch.setenv("NEXUS_LOGIN_PASSWORD_HASH", auth_service.hash_password("legacy-password"))
    monkeypatch.setenv("NEXUS_SESSION_SECRET", "test-only-session-secret-32-characters")

    fake_db.add_user(
        user_id=1,
        email="admin@example.com",
        password="legacy-password",
        role="ADMIN",
        customer_id=None,
        is_active=False,
    )
    with TestClient(role_test_app) as client:
        resp = client.post(
            "/auth/login",
            json={"email": "admin@example.com", "password": "legacy-password"},
        )
        assert resp.status_code == 401


def test_legacy_admin_fallback_works_when_auth_schema_missing(fake_db, role_test_app, monkeypatch):
    fake_db.missing_schema = True
    monkeypatch.setenv("NEXUS_LOGIN_USER", "legacy-admin@example.com")
    monkeypatch.setenv("NEXUS_LOGIN_PASSWORD_HASH", auth_service.hash_password("legacy-strong-password"))
    monkeypatch.setenv("NEXUS_SESSION_SECRET", "test-only-session-secret-32-characters")

    with TestClient(role_test_app) as client:
        resp = client.post(
            "/auth/login",
            json={"username": "legacy-admin@example.com", "password": "legacy-strong-password"},
        )
        assert resp.status_code == 200
        cookie = resp.cookies.get(dashboard_auth.COOKIE)
        assert cookie and cookie.count(".") == 2
        assert resp.json()["user"] == {
            "user_id": 0,
            "email": "legacy-admin@example.com",
            "role": "ADMIN",
            "customer_id": None,
        }
        assert client.get("/auth/me").status_code == 200
        assert client.get("/probe/admin").status_code == 200
        assert client.get("/probe/customer").status_code == 403


def test_login_rate_limiting_and_origin_check(fake_db, role_test_app, monkeypatch):
    monkeypatch.setattr(runtime_settings, "NEXUS_LOGIN_RATE_LIMIT_MAX_ATTEMPTS", 2)
    fake_db.add_user(
        user_id=20,
        email="limited@example.com",
        password="correct-password",
        role="CUSTOMER",
        customer_id=303,
    )
    with TestClient(role_test_app) as client:
        # Cross-origin submission rejected.
        bad_origin = client.post(
            "/auth/login",
            json={"email": "limited@example.com", "password": "correct-password"},
            headers={"Origin": "https://evil.example"},
        )
        assert bad_origin.status_code == 403

        bad_logout = client.post("/auth/logout", headers={"Origin": "https://evil.example"})
        assert bad_logout.status_code == 403

        # Trigger rate limit after 2 failed attempts.
        assert client.post("/auth/login", json={"email": "limited@example.com", "password": "bad1"}).status_code == 401
        assert client.post("/auth/login", json={"email": "limited@example.com", "password": "bad2"}).status_code == 401
        limited = client.post("/auth/login", json={"email": "limited@example.com", "password": "correct-password"})
        assert limited.status_code == 429
        assert "retry-after" in limited.headers


def test_production_sets_secure_cookie_flag(fake_db, role_test_app, monkeypatch):
    monkeypatch.setattr(runtime_settings, "NEXUS_ENV", "production")
    fake_db.add_user(
        user_id=30,
        email="prod@example.com",
        password="strong-prod-password",
        role="ADMIN",
        customer_id=None,
    )
    with TestClient(role_test_app) as client:
        resp = client.post(
            "/auth/login",
            json={"email": "prod@example.com", "password": "strong-prod-password"},
        )
        assert resp.status_code == 200
        assert "secure" in resp.headers["set-cookie"].lower()


def test_no_secrets_emitted_in_observability_events(fake_db, role_test_app, monkeypatch):
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(auth_service, "emit", lambda event, **fields: events.append((event, fields)))
    monkeypatch.setattr(dashboard_auth, "emit", lambda event, **fields: events.append((event, fields)))

    secret_pw = "super-secret-password-999"
    user = fake_db.add_user(
        user_id=40,
        email="private@example.com",
        password=secret_pw,
        role="CUSTOMER",
        customer_id=404,
    )
    with TestClient(role_test_app) as client:
        resp = client.post("/auth/login", json={"email": "private@example.com", "password": secret_pw})
        assert resp.status_code == 200
        raw_token = resp.cookies[dashboard_auth.COOKIE]
        token_hash = auth_service.hash_session_token(raw_token)
        client.post("/auth/logout")

    serialized = repr(events)
    assert secret_pw not in serialized
    assert user.password_hash not in serialized
    assert "private@example.com" not in serialized
    assert raw_token not in serialized
    assert token_hash not in serialized


def test_main_app_auth_me_requires_valid_db_session(fake_db):
    fake_db.add_user(
        user_id=50,
        email="main@example.com",
        password="main-strong-password",
        role="CUSTOMER",
        customer_id=505,
    )
    with TestClient(nexus_app) as client:
        assert client.get("/auth/me").status_code == 401
        resp = client.post("/auth/login", json={"email": "main@example.com", "password": "main-strong-password"})
        assert resp.status_code == 200
        me = client.get("/auth/me")
        assert me.status_code == 200
        assert me.json()["customer_id"] == 505
        assert me.headers["cache-control"] == "no-store"
        assert me.headers["vary"] == "Cookie"
        client.post("/auth/logout")
        assert client.get("/auth/me").status_code == 401
