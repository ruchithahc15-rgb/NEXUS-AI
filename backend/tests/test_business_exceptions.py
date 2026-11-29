
from fastapi.testclient import TestClient
from unittest.mock import patch

from backend.main import app


client = TestClient(app)


@patch(
    "backend.routers.business.business_service.get_monthly_sales_data",
    side_effect=Exception("Database error")
)
def test_monthly_sales_server_error(mock_service):
    response = client.get("/api/v1/business/monthly-sales")

    assert response.status_code == 500
    assert response.json()["detail"] == "Unable to retrieve monthly sales data"


@patch(
    "backend.routers.business.business_service.get_revenue_comparison",
    side_effect=Exception("Database error")
)
def test_revenue_comparison_server_error(mock_service):
    response = client.get(
        "/api/v1/business/revenue-comparison",
        params={"from_month": "2026-09", "to_month": "2026-10"}
    )

    assert response.status_code == 500
    assert response.json()["detail"] == "Unable to compare monthly revenue"


@patch(
    "backend.routers.business.business_service.get_revenue_comparison",
    side_effect=LookupError("No revenue data found")
)
def test_revenue_comparison_not_found(mock_service):
    response = client.get(
        "/api/v1/business/revenue-comparison",
        params={"from_month": "2026-09", "to_month": "2026-10"}
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "No revenue data found"


@patch(
    "backend.routers.business.business_service.get_payment_failure_analysis",
    side_effect=Exception("Database error")
)
def test_payment_failure_server_error(mock_service):
    response = client.get("/api/v1/business/payment-failure-analysis")

    assert response.status_code == 500
    assert response.json()["detail"] == "Unable to analyze payment failures"


@patch(
    "backend.routers.business.business_service.get_product_revenue_analysis",
    side_effect=Exception("Database error")
)
def test_product_revenue_server_error(mock_service):
    response = client.get("/api/v1/business/product-revenue-analysis")

    assert response.status_code == 500
    assert response.json()["detail"] == "Unable to analyze product revenue"


@patch(
    "backend.routers.business.business_service.get_regional_revenue_analysis",
    side_effect=Exception("Database error")
)
def test_regional_revenue_server_error(mock_service):
    response = client.get("/api/v1/business/regional-revenue-analysis")

    assert response.status_code == 500
    assert response.json()["detail"] == "Unable to analyze regional revenue"
