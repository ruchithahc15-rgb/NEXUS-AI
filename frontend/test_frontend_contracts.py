from pathlib import Path


FRONTEND = Path(__file__).parent


def test_agent_intelligence_navigation_replaces_jobs():
    html = (FRONTEND / "index.html").read_text(encoding="utf-8")
    assert 'data-view="agent-intelligence"' in html
    assert 'data-view="jobs"' not in html
    assert "Intelligent routing" in html
    assert "Partial failure recovery" in html


def test_dark_neon_foundation_has_blue_cyan_tokens_without_purple():
    css = (FRONTEND / "style.css").read_text(encoding="utf-8").lower()
    assert "#070b14" in css
    assert "#1e5bd8" in css
    assert "#34ccf4" in css
    assert "purple" not in css
    assert "violet" not in css


def test_frontend_keeps_existing_supported_job_operations():
    javascript = (FRONTEND / "app.js").read_text(encoding="utf-8")
    assert "/api/v1/agents/jobs" in javascript
    assert 'method: "delete"' in javascript.lower()
    assert "/health/observability" in javascript


def test_frontend_login_and_role_aware_auth_contracts():
    login_html = (FRONTEND / "login.html").read_text(encoding="utf-8")
    assert "/auth/login" in login_html
    assert "email:" in login_html
    assert "username:" not in login_html

    index_html = (FRONTEND / "index.html").read_text(encoding="utf-8")
    assert 'data-role-only="ADMIN"' in index_html
    assert 'data-role-only="CUSTOMER"' in index_html
    assert 'id="customer-records"' in index_html
    assert 'id="session-user"' in index_html

    javascript = (FRONTEND / "app.js").read_text(encoding="utf-8")
    assert "/auth/me" in javascript
    assert "/auth/logout" in javascript
    assert "/api/v1/customers/me/orders" in javascript
    assert "/api/v1/customers/me/payments" in javascript
    assert "/api/v1/customers/me/complaints" in javascript
    assert "response.status === 401" in javascript
    assert 'location.replace("login.html")' in javascript
