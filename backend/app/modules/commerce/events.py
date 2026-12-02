"""Domain events of the commerce module (a plain in-process hook, no extra dependency).

Task 028 registers handlers here (order emails, download access). The service emits an event
only *after* the change was committed, and a failing handler is logged, never raised: the
payment is already recorded and Stripe must get its 200.

    from app.modules.commerce import events

    @events.on_order_paid
    def send_confirmation(event: events.OrderPaid) -> None: ...
"""

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OrderPaid:
    order_id: uuid.UUID
    order_number: str
    user_id: uuid.UUID | None
    email: str | None
    currency: str
    total: int
    # The plain guest access token (only the hash is stored), so the email can link to
    # `/commerce/orders/by-token/<token>`. None for orders of logged-in users.
    access_token: str | None


@dataclass(frozen=True)
class OrderRefunded:
    order_id: uuid.UUID
    order_number: str
    user_id: uuid.UUID | None
    email: str | None
    currency: str
    refunded_amount: int
    fully_refunded: bool


_paid_handlers: list[Callable[[OrderPaid], None]] = []
_refunded_handlers: list[Callable[[OrderRefunded], None]] = []


def on_order_paid(handler: Callable[[OrderPaid], None]) -> Callable[[OrderPaid], None]:
    """Register `handler` for paid orders (usable as a decorator)."""
    _paid_handlers.append(handler)
    return handler


def on_order_refunded(
    handler: Callable[[OrderRefunded], None],
) -> Callable[[OrderRefunded], None]:
    """Register `handler` for refunds (usable as a decorator)."""
    _refunded_handlers.append(handler)
    return handler


def clear_handlers() -> None:
    """For tests."""
    _paid_handlers.clear()
    _refunded_handlers.clear()


def emit_order_paid(event: OrderPaid) -> None:
    for handler in list(_paid_handlers):
        try:
            handler(event)
        except Exception:  # a handler must never break the webhook
            logger.exception("order_paid handler failed for %s", event.order_number)


def emit_order_refunded(event: OrderRefunded) -> None:
    for handler in list(_refunded_handlers):
        try:
            handler(event)
        except Exception:  # a handler must never break the webhook
            logger.exception("order_refunded handler failed for %s", event.order_number)
