from fastapi import APIRouter, Depends, HTTPException, Query

from backend.auth.models import AuthenticatedUser, require_customer_id
from backend.dashboard_auth import (
    get_current_user,
    reject_identity_query_params,
    require_customer,
)
from backend.services import customer_service


router = APIRouter(
    prefix="/api/v1/customers",
    tags=["Customer Operations"],
    dependencies=[Depends(reject_identity_query_params)],
)


# 1. Unresolved Payment Complaints (ADMIN: global, CUSTOMER: own only)
@router.get("/unresolved-payment-complaints")
def get_unresolved_payment_complaints(
    user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        if user.role == "ADMIN":
            return customer_service.get_unresolved_payment_complaints()
        if user.role == "CUSTOMER":
            customer_id = require_customer_id(user)
            return customer_service.get_customer_complaints(
                customer_id,
                only_open_payment=True,
                limit=200,
            )
        raise HTTPException(status_code=403, detail="Unauthorized role")
    except PermissionError as error:
        raise HTTPException(status_code=403, detail="Customer identity required") from error
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Unable to retrieve unresolved payment complaints",
        )


# 2. Customer Complaint Summary (ADMIN: global, CUSTOMER: own only)
@router.get("/complaint-summary")
def get_complaint_summary(
    user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        if user.role == "ADMIN":
            return customer_service.get_complaint_summary()
        if user.role == "CUSTOMER":
            customer_id = require_customer_id(user)
            return customer_service.get_customer_complaint_summary(customer_id)
        raise HTTPException(status_code=403, detail="Unauthorized role")
    except PermissionError as error:
        raise HTTPException(status_code=403, detail="Customer identity required") from error
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Unable to retrieve complaint summary",
        )


# 3. Authenticated Customer Self-Service Orders
@router.get("/me/orders")
def get_my_orders(
    order_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    user: AuthenticatedUser = Depends(require_customer),
):
    try:
        customer_id = require_customer_id(user)
        return customer_service.get_customer_orders(
            customer_id,
            order_id=order_id,
            limit=limit,
        )
    except PermissionError as error:
        raise HTTPException(status_code=403, detail="Customer identity required") from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Unable to retrieve customer orders",
        )


# 4. Authenticated Customer Self-Service Payments
@router.get("/me/payments")
def get_my_payments(
    payment_id: int | None = Query(default=None, ge=1),
    order_id: int | None = Query(default=None, ge=1),
    payment_status: str = Query(default="", max_length=32),
    limit: int = Query(default=50, ge=1, le=200),
    user: AuthenticatedUser = Depends(require_customer),
):
    try:
        customer_id = require_customer_id(user)
        return customer_service.get_customer_payments(
            customer_id,
            payment_id=payment_id,
            order_id=order_id,
            payment_status=payment_status,
            limit=limit,
        )
    except PermissionError as error:
        raise HTTPException(status_code=403, detail="Customer identity required") from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Unable to retrieve customer payments",
        )


# 5. Authenticated Customer Self-Service Complaints
@router.get("/me/complaints")
def get_my_complaints(
    issue_type: str = Query(default="", max_length=64),
    status: str = Query(default="", max_length=32),
    priority: str = Query(default="", max_length=32),
    limit: int = Query(default=50, ge=1, le=200),
    user: AuthenticatedUser = Depends(require_customer),
):
    try:
        customer_id = require_customer_id(user)
        return customer_service.get_customer_complaints(
            customer_id,
            issue_type=issue_type,
            status=status,
            priority=priority,
            limit=limit,
        )
    except PermissionError as error:
        raise HTTPException(status_code=403, detail="Customer identity required") from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Unable to retrieve customer complaints",
        )
