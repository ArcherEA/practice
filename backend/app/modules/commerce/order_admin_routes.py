"""Order list and detail for admins, mounted at /api/v1/commerce/admin/orders."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import RequireAdmin, SessionDep
from app.modules.commerce import orders, service
from app.modules.commerce.models import OrderStatus
from app.modules.commerce.order_schemas import OrderAdmin, OrdersPublic

router = APIRouter(prefix="/admin/orders", dependencies=[RequireAdmin])

Skip = Annotated[int, Query(ge=0)]
Limit = Annotated[int, Query(ge=1, le=100)]


@router.get("", response_model=OrdersPublic)
def read_orders_admin(
    session: SessionDep,
    skip: Skip = 0,
    limit: Limit = 20,
    status: OrderStatus | None = None,
    q: Annotated[
        str | None, Query(description="Order number or email contains")
    ] = None,
    currency: str | None = None,
    created_from: Annotated[datetime | None, Query(description="Inclusive")] = None,
    created_to: Annotated[datetime | None, Query(description="Exclusive")] = None,
) -> OrdersPublic:
    """All orders (including unpaid and expired ones), newest first."""
    return orders.list_orders_admin(
        session,
        skip=skip,
        limit=limit,
        status=status,
        q=q,
        currency=service.require_currency(currency) if currency else None,
        created_from=created_from,
        created_to=created_to,
    )


@router.get("/{number}", response_model=OrderAdmin)
def read_order_admin(session: SessionDep, number: str) -> OrderAdmin:
    order = orders.get_order_admin(session, number)
    return orders.to_order_admin(session, order)
