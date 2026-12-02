"""Checkout, Stripe webhook and order reads (mounted under /api/v1/commerce)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel

from app.api.deps import CurrentUser, SessionDep
from app.core.client_ip import get_client_ip
from app.modules.commerce import orders, payments
from app.modules.commerce.deps import OptionalUser
from app.modules.commerce.order_schemas import (
    CheckoutConflictResponse,
    CheckoutCreate,
    CheckoutCreated,
    CheckoutStatus,
    OrderPublic,
    OrdersPublic,
)

router = APIRouter()

Gateway = Annotated[payments.PaymentsGateway, Depends(payments.get_payments)]
Skip = Annotated[int, Query(ge=0)]
Limit = Annotated[int, Query(ge=1, le=100)]


class WebhookResult(BaseModel):
    result: str


@router.post(
    "/checkout",
    response_model=CheckoutCreated,
    responses={
        409: {
            "model": CheckoutConflictResponse,
            "description": "Lines that are no longer available or changed price",
        },
        429: {"description": "Too many checkouts"},
        503: {"description": "Payments are not configured or Stripe is unavailable"},
    },
)
def create_checkout(
    request: Request,
    session: SessionDep,
    gateway: Gateway,
    user: OptionalUser,
    data: CheckoutCreate,
) -> CheckoutCreated:
    """Reserve the items and return the Stripe-hosted payment page. Guests may buy.

    Prices always come from the catalog. If any line is gone or changed price the answer is
    409 with the list of those lines and nothing is reserved.
    """
    if not gateway.is_configured():
        raise HTTPException(status_code=503, detail="Payments are not configured")
    ip = get_client_ip(request)
    reserved = orders.reserve(
        session, user=user, key=orders.client_key(user, ip), data=data
    )
    url = orders.start_payment(session, gateway, reserved, user)
    return CheckoutCreated(checkout_url=url, order_number=reserved.order.number)


@router.get("/checkout/{session_id}/status", response_model=CheckoutStatus)
def read_checkout_status(session: SessionDep, session_id: str) -> CheckoutStatus:
    """Poll from the success page: the order is `paid` once Stripe's webhook arrived."""
    return orders.checkout_status(session, session_id)


@router.post("/stripe/webhook", response_model=WebhookResult, include_in_schema=False)
async def stripe_webhook(
    request: Request,
    session: SessionDep,
    gateway: Gateway,
    stripe_signature: Annotated[str | None, Header(alias="Stripe-Signature")] = None,
) -> WebhookResult:
    """Stripe calls this. The signature of the raw body is verified; no login."""
    payload = await request.body()
    try:
        event = gateway.construct_event(payload, stripe_signature)
    except payments.PaymentError as error:
        raise HTTPException(
            status_code=error.status_code, detail=error.message
        ) from None
    except payments.InvalidWebhookError:
        raise HTTPException(status_code=400, detail="Invalid signature") from None
    return WebhookResult(result=orders.handle_event(session, event))


@router.get("/orders", response_model=OrdersPublic)
def read_my_orders(
    session: SessionDep, current_user: CurrentUser, skip: Skip = 0, limit: Limit = 20
) -> OrdersPublic:
    """The current user's paid orders, newest first."""
    return orders.list_my_orders(session, current_user, skip=skip, limit=limit)


@router.get("/orders/by-token/{token}", response_model=OrderPublic)
def read_order_by_token(session: SessionDep, token: str) -> OrderPublic:
    """A guest's order, opened with the secret link from the confirmation email."""
    order = orders.get_order_by_token(session, token)
    return orders.to_order_public(session, order)


@router.get("/orders/{number}", response_model=OrderPublic)
def read_order(
    session: SessionDep, current_user: CurrentUser, number: str
) -> OrderPublic:
    """One order; only its owner or an admin (anyone else gets 404)."""
    order = orders.get_order_for_user(session, number, current_user)
    return orders.to_order_public(session, order)
