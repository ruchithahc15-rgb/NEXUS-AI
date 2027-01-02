import pytest

from backend.auth.models import AuthenticatedUser


_TEST_ADMIN_USER = AuthenticatedUser(
    user_id=0,
    email="test-admin@example.com",
    role="ADMIN",
    customer_id=None,
)


@pytest.fixture(autouse=True)
def authenticated_route_tests(request, monkeypatch):
    # Legacy route tests exercise handlers with an authenticated ADMIN caller.
    # Session/auth/authz enforcement is covered separately by test_dashboard_auth,
    # test_auth_stage2, and test_authz_stage3.
    module_name = request.module.__name__
    if module_name.endswith(("test_dashboard_auth", "test_auth_stage2", "test_authz_stage3", "test_e2e_stage6")):
        return

    def fake_get_authenticated_user(req):
        req.state.user = _TEST_ADMIN_USER
        req.state._nexus_auth_resolved = True
        return _TEST_ADMIN_USER

    monkeypatch.setattr("backend.main.get_authenticated_user", fake_get_authenticated_user)
    monkeypatch.setattr("backend.dashboard_auth.get_authenticated_user", fake_get_authenticated_user)
    monkeypatch.setattr("backend.main.authenticated", lambda req: True)
