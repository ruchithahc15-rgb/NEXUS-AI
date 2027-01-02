import hashlib

from fastapi.testclient import TestClient

from backend.main import app


def test_dashboard_requires_valid_session(monkeypatch):
    salt = b"test-only-salt"
    digest = hashlib.pbkdf2_hmac("sha256", b"test-password", salt, 600000).hex()
    monkeypatch.setenv("NEXUS_LOGIN_USER", "test@example.com")
    monkeypatch.setenv("NEXUS_LOGIN_PASSWORD_HASH", salt.hex() + ":" + digest)
    monkeypatch.setenv("NEXUS_SESSION_SECRET", "test-only-session-secret-32-characters")
    with TestClient(app) as client:
        assert client.get("/dashboard/", follow_redirects=False).status_code == 303
        assert client.get("/api/v1/database/health").status_code == 401
        assert client.get("/dashboard/login.html").status_code == 200
        assert client.post("/auth/login", json={"username": "test@example.com", "password": "wrong"}).status_code == 401
        assert client.post("/auth/login", json={"username": "test@example.com", "password": "test-password"}).status_code == 200
        assert client.get("/dashboard/").status_code == 200
        assert client.post("/auth/logout").status_code == 200
        assert client.get("/dashboard/", follow_redirects=False).status_code == 303
