from fastapi.testclient import TestClient

from backend.main import app


def test_dashboard_assets():
    with TestClient(app) as client:
        page = client.get("/dashboard/")
        assert page.status_code == 200
        assert "Agent workspace" in page.text
        assert client.get("/dashboard/app.js").status_code == 200
        assert client.get("/dashboard/style.css").status_code == 200
