"""Database tables of the commerce module (they always exist, even if the module is off).

Money is stored as **integer minor units** (cents; whole yen for zero-decimal
currencies), never as floats. Enums are plain VARCHAR columns, like `User.role`.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.models import get_datetime_utc


class ProductType(StrEnum):
    digital = "digital"
    physical = "physical"
    service = "service"


class ProductStatus(StrEnum):
    draft = "draft"
    published = "published"
    archived = "archived"


class ProductCategory(SQLModel, table=True):
    __tablename__ = "product_category"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    name: str = Field(min_length=1, max_length=100)
    slug: str = Field(unique=True, index=True, max_length=80)
    position: int = Field(default=0, sa_column_kwargs={"server_default": "0"})


class Product(SQLModel, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    type: ProductType = Field(sa_type=String(20), nullable=False, index=True)
    slug: str = Field(unique=True, index=True, max_length=80)
    title: str = Field(max_length=255)
    # Tiptap JSON, validated by `app.core.richtext.sanitize_body` before it is stored.
    description: dict[str, object] = Field(sa_type=JSONB, nullable=False)
    status: ProductStatus = Field(
        default=ProductStatus.draft,
        sa_type=String(20),
        sa_column_kwargs={"nullable": False, "server_default": "draft"},
        index=True,
    )
    category_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="product_category.id",
        ondelete="SET NULL",
        index=True,
    )
    # Ordered ids (strings) of **public** image files; the first one is the main image.
    image_file_ids: list[str] = Field(
        default_factory=list,
        sa_type=JSONB,
        sa_column_kwargs={"nullable": False, "server_default": "[]"},
    )
    seo_title: str | None = Field(default=None, max_length=255)
    seo_description: str | None = Field(default=None, max_length=500)
    created_at: datetime = Field(
        default_factory=get_datetime_utc, sa_type=DateTime(timezone=True)
    )
    updated_at: datetime = Field(
        default_factory=get_datetime_utc, sa_type=DateTime(timezone=True)
    )
    published_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class ProductOption(SQLModel, table=True):
    """An option such as "Size" with its allowed values (at most 3 options per product)."""

    __tablename__ = "product_option"
    __table_args__ = (UniqueConstraint("product_id", "name", name="uq_option_name"),)

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    product_id: uuid.UUID = Field(
        foreign_key="product.id", ondelete="CASCADE", index=True
    )
    name: str = Field(min_length=1, max_length=50)
    position: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    values: list[str] = Field(
        default_factory=list,
        sa_type=JSONB,
        sa_column_kwargs={"nullable": False, "server_default": "[]"},
    )


class Variant(SQLModel, table=True):
    __tablename__ = "product_variant"
    __table_args__ = (
        UniqueConstraint("product_id", "options_key", name="uq_variant_options"),
        CheckConstraint("stock IS NULL OR stock >= 0", name="ck_variant_stock"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    product_id: uuid.UUID = Field(
        foreign_key="product.id", ondelete="CASCADE", index=True
    )
    sku: str = Field(unique=True, index=True, max_length=64)
    # {"Size": "M"}; keys = the product's option names (empty for a product without options).
    option_values: dict[str, str] = Field(
        default_factory=dict,
        sa_type=JSONB,
        sa_column_kwargs={"nullable": False, "server_default": "{}"},
    )
    # Canonical form of `option_values`, so the combination is unique per product.
    options_key: str = Field(max_length=500)
    # Physical: units left. None = unlimited (the default for digital and service).
    stock: int | None = Field(default=None)
    # Digital only: the PRIVATE file delivered after payment. RESTRICT: a file in use
    # cannot be removed by deleting its owner or the file itself.
    file_id: uuid.UUID | None = Field(
        default=None, foreign_key="file.id", ondelete="RESTRICT", index=True
    )
    is_active: bool = Field(
        default=True, sa_column_kwargs={"nullable": False, "server_default": "true"}
    )
    position: int = Field(default=0, sa_column_kwargs={"server_default": "0"})


class VariantPrice(SQLModel, table=True):
    __tablename__ = "variant_price"
    __table_args__ = (CheckConstraint("amount > 0", name="ck_variant_price_amount"),)

    variant_id: uuid.UUID = Field(
        foreign_key="product_variant.id", primary_key=True, ondelete="CASCADE"
    )
    currency: str = Field(primary_key=True, max_length=3)
    amount: int = Field(sa_type=BigInteger)


class ServiceSlot(SQLModel, table=True):
    """A fixed bookable time window of a service product (stored in UTC)."""

    __tablename__ = "service_slot"
    __table_args__ = (
        UniqueConstraint("product_id", "starts_at", "ends_at", name="uq_slot_window"),
        CheckConstraint("ends_at > starts_at", name="ck_slot_window"),
        CheckConstraint("capacity >= 1", name="ck_slot_capacity"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    product_id: uuid.UUID = Field(
        foreign_key="product.id", ondelete="CASCADE", index=True
    )
    starts_at: datetime = Field(sa_type=DateTime(timezone=True), index=True)
    ends_at: datetime = Field(sa_type=DateTime(timezone=True))
    capacity: int
    is_active: bool = Field(
        default=True, sa_column_kwargs={"nullable": False, "server_default": "true"}
    )


class OrderStatus(StrEnum):
    pending = "pending"  # created, waiting for the Stripe payment
    paid = "paid"
    fulfilled = "fulfilled"  # set by task 028 (shipped / delivered)
    cancelled = "cancelled"
    expired = "expired"  # not paid in time; holds released
    refunded = "refunded"
    partially_refunded = "partially_refunded"


# Statuses in which the goods were really sold (seats are gone).
SOLD_STATUSES = (
    OrderStatus.paid,
    OrderStatus.fulfilled,
    OrderStatus.partially_refunded,
)


class Order(SQLModel, table=True):
    """One checkout. Prices and texts are copied (`OrderLine`), never re-read from the catalog."""

    __tablename__ = "shop_order"
    __table_args__ = (
        CheckConstraint(
            "subtotal >= 0 AND shipping >= 0 AND total >= 0 AND refunded_amount >= 0",
            name="ck_order_amounts",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    # Public, human-readable number such as ORD-7K3M9QXA.
    number: str = Field(unique=True, index=True, max_length=20)
    # Null for guests; set to null when the account is deleted (the order is kept).
    user_id: uuid.UUID | None = Field(
        default=None, foreign_key="user.id", ondelete="SET NULL", index=True
    )
    # Guests: filled from Stripe when the payment succeeds.
    email: str | None = Field(default=None, max_length=255)
    currency: str = Field(max_length=3)
    status: OrderStatus = Field(
        default=OrderStatus.pending,
        sa_type=String(20),
        sa_column_kwargs={"nullable": False, "server_default": "pending"},
        index=True,
    )
    subtotal: int = Field(sa_type=BigInteger)
    shipping: int = Field(sa_type=BigInteger, sa_column_kwargs={"server_default": "0"})
    total: int = Field(sa_type=BigInteger)
    # Money given back so far (from the Stripe `charge.refunded` events).
    refunded_amount: int = Field(
        default=0, sa_type=BigInteger, sa_column_kwargs={"server_default": "0"}
    )
    # Name and address as Stripe collected them (physical orders only).
    shipping_address: dict[str, object] | None = Field(default=None, sa_type=JSONB)
    stripe_session_id: str | None = Field(
        default=None, unique=True, index=True, max_length=255
    )
    stripe_payment_intent_id: str | None = Field(
        default=None, index=True, max_length=255
    )
    # SHA-256 of the guest access token (the token itself is only sent by email).
    access_token_hash: str | None = Field(
        default=None, unique=True, index=True, max_length=64
    )
    # "u:<user id>" or "ip:<hash>": what the checkout rate limit counts.
    client_key: str = Field(max_length=80, index=True)
    created_at: datetime = Field(
        default_factory=get_datetime_utc, sa_type=DateTime(timezone=True), index=True
    )
    # End of the hold and of the Stripe session.
    expires_at: datetime = Field(sa_type=DateTime(timezone=True))
    paid_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class OrderLine(SQLModel, table=True):
    __tablename__ = "order_line"
    __table_args__ = (CheckConstraint("quantity >= 1", name="ck_order_line_quantity"),)

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    order_id: uuid.UUID = Field(
        foreign_key="shop_order.id", ondelete="CASCADE", index=True
    )
    # Catalog references; null when the catalog row is deleted (the snapshot stays).
    product_id: uuid.UUID | None = Field(
        default=None, foreign_key="product.id", ondelete="SET NULL", index=True
    )
    variant_id: uuid.UUID | None = Field(
        default=None, foreign_key="product_variant.id", ondelete="SET NULL", index=True
    )
    slot_id: uuid.UUID | None = Field(
        default=None, foreign_key="service_slot.id", ondelete="SET NULL", index=True
    )
    # --- snapshot at checkout time ---
    product_type: ProductType = Field(sa_type=String(20), nullable=False)
    title: str = Field(max_length=255)
    option_values: dict[str, str] = Field(
        default_factory=dict,
        sa_type=JSONB,
        sa_column_kwargs={"nullable": False, "server_default": "{}"},
    )
    sku: str = Field(max_length=64)
    unit_price: int = Field(sa_type=BigInteger)
    quantity: int
    slot_starts_at: datetime | None = Field(
        default=None, sa_type=DateTime(timezone=True)
    )
    slot_ends_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class StockHold(SQLModel, table=True):
    """Stock or seats reserved for a pending order until `expires_at`.

    An expired row no longer counts, so a missed webhook never locks stock forever.
    """

    __tablename__ = "stock_hold"
    __table_args__ = (
        CheckConstraint("quantity >= 1", name="ck_stock_hold_quantity"),
        CheckConstraint(
            "variant_id IS NOT NULL OR slot_id IS NOT NULL", name="ck_stock_hold_target"
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    order_id: uuid.UUID = Field(
        foreign_key="shop_order.id", ondelete="CASCADE", index=True
    )
    variant_id: uuid.UUID | None = Field(
        default=None, foreign_key="product_variant.id", ondelete="CASCADE", index=True
    )
    slot_id: uuid.UUID | None = Field(
        default=None, foreign_key="service_slot.id", ondelete="CASCADE", index=True
    )
    quantity: int
    expires_at: datetime = Field(sa_type=DateTime(timezone=True), index=True)


class StripeEvent(SQLModel, table=True):
    """Ids of the webhook events already processed (idempotency)."""

    __tablename__ = "stripe_event"

    id: str = Field(primary_key=True, max_length=255)
    type: str = Field(max_length=100)
    received_at: datetime = Field(
        default_factory=get_datetime_utc, sa_type=DateTime(timezone=True)
    )
