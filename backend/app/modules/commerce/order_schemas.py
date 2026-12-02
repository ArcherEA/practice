"""Request and response schemas for checkout and orders."""

import uuid
from datetime import datetime
from typing import Literal

from sqlmodel import Field, SQLModel

from app.modules.commerce.models import OrderStatus, ProductType

MAX_CHECKOUT_LINES = 20
MAX_LINE_QUANTITY = 10


class CheckoutLine(SQLModel):
    variant_id: uuid.UUID
    quantity: int = Field(ge=1, le=MAX_LINE_QUANTITY)
    slot_id: uuid.UUID | None = Field(
        default=None, description="Required for service products, not allowed otherwise"
    )
    expected_price: int | None = Field(
        default=None,
        ge=0,
        description="The unit price the visitor saw (minor units); a different current "
        "price answers 409 `price_changed` instead of charging more",
    )


class CheckoutCreate(SQLModel):
    currency: str = Field(min_length=3, max_length=3)
    lines: list[CheckoutLine] = Field(min_length=1, max_length=MAX_CHECKOUT_LINES)


class CheckoutCreated(SQLModel):
    checkout_url: str = Field(description="Stripe-hosted payment page to redirect to")
    order_number: str


ProblemReason = Literal[
    "unavailable", "sold_out", "insufficient_stock", "price_changed", "slot_unavailable"
]


class CheckoutProblem(SQLModel):
    variant_id: uuid.UUID
    slot_id: uuid.UUID | None = None
    reason: ProblemReason
    message: str
    available: int | None = Field(
        default=None, description="Units or seats still available (insufficient_stock)"
    )
    current_price: int | None = Field(
        default=None, description="The price now (price_changed)"
    )


class CheckoutConflict(SQLModel):
    message: str
    lines: list[CheckoutProblem]


class CheckoutConflictResponse(SQLModel):
    """Body of a 409 from `POST /commerce/checkout`."""

    detail: CheckoutConflict


class CheckoutStatus(SQLModel):
    status: OrderStatus
    order_number: str
    currency: str
    total: int


class OrderLinePublic(SQLModel):
    id: uuid.UUID
    product_id: uuid.UUID | None
    variant_id: uuid.UUID | None
    slot_id: uuid.UUID | None
    product_type: ProductType
    title: str
    option_values: dict[str, str]
    sku: str
    unit_price: int
    quantity: int
    slot_starts_at: datetime | None
    slot_ends_at: datetime | None


class OrderSummary(SQLModel):
    id: uuid.UUID
    number: str
    status: OrderStatus
    email: str | None
    currency: str
    total: int
    item_count: int
    created_at: datetime
    paid_at: datetime | None


class OrderPublic(SQLModel):
    id: uuid.UUID
    number: str
    status: OrderStatus
    email: str | None
    currency: str
    subtotal: int
    shipping: int
    total: int
    refunded_amount: int
    shipping_address: dict[str, object] | None
    created_at: datetime
    paid_at: datetime | None
    lines: list[OrderLinePublic]


class OrderAdmin(OrderPublic):
    user_id: uuid.UUID | None
    stripe_session_id: str | None
    stripe_payment_intent_id: str | None


class OrdersPublic(SQLModel):
    data: list[OrderSummary]
    count: int
