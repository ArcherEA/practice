"""Checkout, orders and the Stripe webhook (business logic).

Flow: `reserve` validates the cart against **our** catalog, takes the row locks, creates a
pending order with its holds and commits. `start_payment` then creates the Stripe Checkout
Session (no database lock is held during the network call). Stripe tells us the result by
webhook (`handle_event`), which is verified, idempotent and tolerant of late or repeated
events. See `availability.py` for how stock and holds add up.
"""

import hashlib
import logging
import secrets
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import ColumnElement, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, func, select

from app.core.config import settings
from app.core.roles import UserRole, has_role
from app.models import User
from app.modules.commerce import availability, events, money, payments, service
from app.modules.commerce.models import (
    Order,
    OrderLine,
    OrderStatus,
    Product,
    ProductStatus,
    ProductType,
    ServiceSlot,
    StockHold,
    StripeEvent,
    Variant,
    VariantPrice,
)
from app.modules.commerce.order_schemas import (
    CheckoutConflict,
    CheckoutCreate,
    CheckoutLine,
    CheckoutProblem,
    CheckoutStatus,
    OrderAdmin,
    OrderLinePublic,
    OrderPublic,
    OrdersPublic,
    OrderSummary,
    ProblemReason,
)

logger = logging.getLogger(__name__)

# Stripe wants a session to live at least 30 minutes; the hold gets a little extra so the
# session is never shorter than that even when the request takes a moment.
HOLD_MARGIN = timedelta(seconds=60)
RATE_WINDOW = timedelta(hours=1)
# Pending orders are only expired by the housekeeping command this long after their end,
# so a payment whose webhook is late is not lost.
EXPIRE_GRACE = timedelta(hours=1)
# No 0/O/1/I/L, so an order number can be read out loud.
_NUMBER_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

HANDLED_EVENTS = frozenset(
    {
        "checkout.session.completed",
        "checkout.session.async_payment_succeeded",
        "checkout.session.async_payment_failed",
        "checkout.session.expired",
        "charge.refunded",
    }
)


# --- small helpers ---


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _lock(session: Session, key: str) -> None:
    """Serialise one client's checkouts (released at commit): the rate limit cannot be overshot."""
    session.connection().execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key}
    )


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def client_key(user: User | None, ip: str | None) -> str:
    """What the rate limit counts: the user, or a hash of the IP address (never the raw IP)."""
    if user is not None:
        return f"u:{user.id}"
    digest = hashlib.sha256(f"{settings.SECRET_KEY}:{ip or 'unknown'}".encode())
    return f"ip:{digest.hexdigest()[:32]}"


def _new_number() -> str:
    return "ORD-" + "".join(secrets.choice(_NUMBER_ALPHABET) for _ in range(8))


def _display_title(title: str, option_values: dict[str, str]) -> str:
    if not option_values:
        return title
    options = ", ".join(f"{k}: {v}" for k, v in option_values.items())
    return f"{title} ({options})"


def _conflict(problems: list[CheckoutProblem]) -> HTTPException:
    body = CheckoutConflict(
        message="Some items are no longer available or their price changed",
        lines=problems,
    )
    return HTTPException(status_code=409, detail=body.model_dump(mode="json"))


# --- checkout ---


@dataclass(frozen=True)
class Reserved:
    order: Order
    items: list[payments.CheckoutLineItem]
    requires_shipping: bool


def _check_rate_limit(session: Session, key: str, user: User | None) -> None:
    _lock(session, f"commerce-checkout:{key}")
    if user is not None and user.is_superuser:
        return
    recent = session.exec(
        select(func.count())
        .select_from(Order)
        .where(
            Order.client_key == key,
            col(Order.created_at) >= service.now() - RATE_WINDOW,
        )
    ).one()
    if recent >= settings.CHECKOUTS_PER_HOUR:
        raise HTTPException(
            status_code=429, detail="Too many checkouts, try again later"
        )


def _merge_lines(lines: list[CheckoutLine]) -> list[CheckoutLine]:
    """The same variant (and slot) twice becomes one line."""
    merged: dict[tuple[uuid.UUID, uuid.UUID | None], CheckoutLine] = {}
    for line in lines:
        key = (line.variant_id, line.slot_id)
        if key in merged:
            first = merged[key]
            merged[key] = first.model_copy(
                update={"quantity": first.quantity + line.quantity}
            )
        else:
            merged[key] = line
    return list(merged.values())


def _problem(
    line: CheckoutLine,
    reason: ProblemReason,
    message: str,
    *,
    available: int | None = None,
    current_price: int | None = None,
) -> CheckoutProblem:
    return CheckoutProblem(
        variant_id=line.variant_id,
        slot_id=line.slot_id,
        reason=reason,
        message=message,
        available=available,
        current_price=current_price,
    )


def reserve(
    session: Session, *, user: User | None, key: str, data: CheckoutCreate
) -> Reserved:
    """Validate the cart, lock the stock rows, create the pending order and its holds.

    Everything happens in one transaction that is committed here. Raises 409 with the list of
    problem lines (nothing is created), 422 for a malformed cart, 429 over the rate limit.
    """
    currency = service.require_currency(data.currency)
    lines = _merge_lines(data.lines)
    at = service.now()
    _check_rate_limit(session, key, user)

    # Locks, always in the same order (variants, then slots, each by id): no deadlocks.
    variants = availability.lock_variants(session, {line.variant_id for line in lines})
    slot_ids = {line.slot_id for line in lines if line.slot_id}
    slots = availability.lock_slots(session, slot_ids)
    products = {
        p.id: p
        for p in session.exec(
            select(Product).where(
                col(Product.id).in_({v.product_id for v in variants.values()})
            )
        )
    }
    prices = {
        p.variant_id: p.amount
        for p in session.exec(
            select(VariantPrice).where(
                col(VariantPrice.variant_id).in_(list(variants)),
                VariantPrice.currency == currency,
            )
        )
    }
    held_variants = availability.held_by_variant(session, list(variants), at)
    held_slots = availability.held_by_slot(session, list(slots), at)
    sold_slots = availability.sold_by_slot(session, list(slots))

    problems: list[CheckoutProblem] = []
    valid: list[tuple[CheckoutLine, Variant, Product, int, ServiceSlot | None]] = []
    for line in lines:
        variant = variants.get(line.variant_id)
        product = products.get(variant.product_id) if variant else None
        if (
            variant is None
            or product is None
            or not variant.is_active
            or product.status != ProductStatus.published
        ):
            problems.append(
                _problem(line, "unavailable", "This item is no longer available")
            )
            continue
        slot: ServiceSlot | None = None
        if product.type == ProductType.service:
            if line.slot_id is None:
                raise service._unprocessable(
                    f"'{product.title}' needs a slot (slot_id) to be booked"
                )
            slot = slots.get(line.slot_id)
            if (
                slot is None
                or slot.product_id != product.id
                or not slot.is_active
                or _utc(slot.starts_at) <= at
            ):
                problems.append(
                    _problem(
                        line, "slot_unavailable", "This time slot is not available"
                    )
                )
                continue
        elif line.slot_id is not None:
            raise service._unprocessable(
                f"'{product.title}' is not a service and cannot have a slot"
            )
        if product.type == ProductType.digital and line.quantity > 1:
            raise service._unprocessable(
                f"'{product.title}' is a download: quantity must be 1"
            )
        price = prices.get(variant.id)
        if price is None:
            problems.append(
                _problem(line, "unavailable", f"Not sold in {currency.upper()}")
            )
            continue
        if line.expected_price is not None and line.expected_price != price:
            problems.append(
                _problem(
                    line,
                    "price_changed",
                    "The price changed",
                    current_price=price,
                )
            )
            continue
        valid.append((line, variant, product, price, slot))

    # Stock and seats are checked against the *total* asked per variant / slot.
    demand_variant: dict[uuid.UUID, int] = defaultdict(int)
    demand_slot: dict[uuid.UUID, int] = defaultdict(int)
    for line, variant, _product, _price, slot in valid:
        demand_variant[variant.id] += line.quantity
        if slot is not None:
            demand_slot[slot.id] += line.quantity
    for line, variant, _product, _price, slot in valid:
        left = availability.variant_remaining(
            variant.stock, held_variants.get(variant.id, 0)
        )
        if left is not None and demand_variant[variant.id] > left:
            problems.append(_stock_problem(line, left))
            continue
        if slot is not None:
            seats = availability.slot_remaining(
                slot.capacity, sold_slots.get(slot.id, 0), held_slots.get(slot.id, 0)
            )
            if demand_slot[slot.id] > seats:
                problems.append(_stock_problem(line, seats))
    if problems:
        session.rollback()
        raise _conflict(problems)

    subtotal = sum(price * line.quantity for line, _v, _p, price, _s in valid)
    requires_shipping = any(
        p.type == ProductType.physical for _l, _v, p, _pr, _s in valid
    )
    shipping = settings.SHIPPING_FLAT_RATES.get(currency, 0) if requires_shipping else 0
    expires_at = at + timedelta(minutes=settings.CHECKOUT_HOLD_MINUTES) + HOLD_MARGIN
    order = Order(
        number=_new_number(),
        user_id=user.id if user else None,
        email=user.email if user else None,
        currency=currency,
        subtotal=subtotal,
        shipping=shipping,
        total=subtotal + shipping,
        client_key=key,
        created_at=at,
        expires_at=expires_at,
    )
    session.add(order)
    items: list[payments.CheckoutLineItem] = []
    for line, variant, product, price, slot in valid:
        session.add(
            OrderLine(
                order_id=order.id,
                product_id=product.id,
                variant_id=variant.id,
                slot_id=slot.id if slot else None,
                product_type=product.type,
                title=product.title,
                option_values=dict(variant.option_values),
                sku=variant.sku,
                unit_price=price,
                quantity=line.quantity,
                slot_starts_at=slot.starts_at if slot else None,
                slot_ends_at=slot.ends_at if slot else None,
            )
        )
        if variant.stock is not None or slot is not None:
            session.add(
                StockHold(
                    order_id=order.id,
                    variant_id=variant.id if variant.stock is not None else None,
                    slot_id=slot.id if slot else None,
                    quantity=line.quantity,
                    expires_at=expires_at,
                )
            )
        name = _display_title(product.title, variant.option_values)
        if slot is not None:
            name = f"{name} - {_utc(slot.starts_at):%Y-%m-%d %H:%M} UTC"
        items.append(
            payments.CheckoutLineItem(
                name=name, unit_amount=price, quantity=line.quantity
            )
        )
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(
            status_code=409, detail="Could not create the order, please try again"
        ) from None
    session.refresh(order)
    return Reserved(order=order, items=items, requires_shipping=requires_shipping)


def _stock_problem(line: CheckoutLine, left: int) -> CheckoutProblem:
    if left <= 0:
        return _problem(line, "sold_out", "Sold out", available=0)
    return _problem(
        line,
        "insufficient_stock",
        f"Only {left} left",
        available=left,
    )


def release(session: Session, order: Order, status: OrderStatus) -> None:
    """Free the holds of a pending order and set its final status (caller commits)."""
    for hold in session.exec(select(StockHold).where(StockHold.order_id == order.id)):
        session.delete(hold)
    order.status = status


def start_payment(
    session: Session,
    gateway: payments.PaymentsGateway,
    reserved: Reserved,
    user: User | None,
) -> str:
    """Create the Stripe Checkout Session for a reserved order and return its URL.

    If Stripe cannot be reached the order is cancelled and the holds are released, so the
    buyer can try again at once.
    """
    order = reserved.order
    request = payments.CheckoutSessionRequest(
        order_id=str(order.id),
        order_number=order.number,
        currency=order.currency,
        items=reserved.items,
        success_url=(
            f"{settings.FRONTEND_HOST}/shop/checkout/success"
            "?session_id={CHECKOUT_SESSION_ID}"
        ),
        cancel_url=f"{settings.FRONTEND_HOST}/shop/cart",
        expires_at=_utc(order.expires_at),
        customer_email=user.email if user else None,
        shipping_amount=order.shipping if reserved.requires_shipping else None,
        shipping_countries=tuple(settings.SHIPPING_COUNTRIES),
    )
    try:
        created = gateway.create_checkout_session(request)
    except payments.PaymentError as error:
        _cancel_unstarted(session, order.id)
        raise HTTPException(
            status_code=error.status_code, detail=error.message
        ) from None
    except Exception:
        _cancel_unstarted(session, order.id)
        logger.exception("Unexpected error while creating a checkout session")
        raise HTTPException(
            status_code=502, detail="The payment provider returned an error"
        ) from None
    fresh = session.get(Order, order.id)
    if fresh is not None:
        fresh.stripe_session_id = created.id
        session.commit()
    return created.url


def _cancel_unstarted(session: Session, order_id: uuid.UUID) -> None:
    session.rollback()
    order = session.exec(
        select(Order).where(Order.id == order_id).with_for_update()
    ).first()
    if order is not None and order.status == OrderStatus.pending:
        release(session, order, OrderStatus.cancelled)
    session.commit()


# --- webhook ---


def _text(obj: dict[str, object], key: str) -> str | None:
    value = obj.get(key)
    return value if isinstance(value, str) and value else None


def _mapping(obj: dict[str, object], key: str) -> dict[str, object] | None:
    value = obj.get(key)
    return value if isinstance(value, dict) else None


def _integer(obj: dict[str, object], key: str) -> int | None:
    value = obj.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _find_order(session: Session, obj: dict[str, object]) -> Order | None:
    """The order a Checkout Session belongs to (our id in the metadata, else the session id)."""
    metadata = _mapping(obj, "metadata") or {}
    raw_id = metadata.get("order_id")
    order: Order | None = None
    if isinstance(raw_id, str):
        try:
            order_id = uuid.UUID(raw_id)
        except ValueError:
            order_id = None
        if order_id is not None:
            order = session.exec(
                select(Order).where(Order.id == order_id).with_for_update()
            ).first()
    if order is None and (session_id := _text(obj, "id")):
        order = session.exec(
            select(Order).where(Order.stripe_session_id == session_id).with_for_update()
        ).first()
    return order


def _payment_intent_id(obj: dict[str, object]) -> str | None:
    value = obj.get("payment_intent")
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return _text(value, "id")
    return None


def _shipping_snapshot(obj: dict[str, object]) -> dict[str, object] | None:
    collected = _mapping(obj, "collected_information") or {}
    return _mapping(collected, "shipping_details") or _mapping(obj, "shipping_details")


def _mark_paid(
    session: Session, order: Order, obj: dict[str, object], at: datetime
) -> events.OrderPaid | None:
    if order.status not in (
        OrderStatus.pending,
        OrderStatus.expired,
        OrderStatus.cancelled,
    ):
        return None  # already paid (or refunded): nothing to do
    if order.status != OrderStatus.pending:
        # The hold ran out before the money arrived. The customer paid, so the order stands.
        logger.warning(
            "Order %s was %s when its payment arrived; stock may be oversold",
            order.number,
            order.status,
        )
    lines = session.exec(select(OrderLine).where(OrderLine.order_id == order.id)).all()
    variants = availability.lock_variants(
        session, {line.variant_id for line in lines if line.variant_id}
    )
    for line in lines:
        variant = variants.get(line.variant_id) if line.variant_id else None
        if variant is not None and variant.stock is not None:
            variant.stock = max(variant.stock - line.quantity, 0)
            session.add(variant)
    for hold in session.exec(select(StockHold).where(StockHold.order_id == order.id)):
        session.delete(hold)

    amount_total = _integer(obj, "amount_total")
    if amount_total is not None and amount_total != order.total:
        logger.warning(
            "Order %s: Stripe charged %s but the order total is %s",
            order.number,
            amount_total,
            order.total,
        )
    details = _mapping(obj, "customer_details") or {}
    order.email = _text(details, "email") or _text(obj, "customer_email") or order.email
    order.shipping_address = _shipping_snapshot(obj)
    order.stripe_payment_intent_id = (
        _payment_intent_id(obj) or order.stripe_payment_intent_id
    )
    if order.user_id is None and order.access_token_hash is None:
        token = secrets.token_urlsafe(32)
        order.access_token_hash = hash_token(token)
    else:
        token = None
    order.status = OrderStatus.paid
    order.paid_at = at
    session.add(order)
    return events.OrderPaid(
        order_id=order.id,
        order_number=order.number,
        user_id=order.user_id,
        email=order.email,
        currency=order.currency,
        total=order.total,
        access_token=token,
    )


def _handle_charge_refunded(
    session: Session, obj: dict[str, object]
) -> events.OrderRefunded | None:
    intent = _payment_intent_id(obj)
    order: Order | None = None
    if intent:
        order = session.exec(
            select(Order)
            .where(Order.stripe_payment_intent_id == intent)
            .with_for_update()
        ).first()
    if order is None:
        order = _find_order(session, {"metadata": _mapping(obj, "metadata") or {}})
    if order is None or order.status not in (
        OrderStatus.paid,
        OrderStatus.fulfilled,
        OrderStatus.partially_refunded,
        OrderStatus.refunded,
    ):
        logger.info("charge.refunded for an unknown or unpaid order: ignored")
        return None
    refunded = _integer(obj, "amount_refunded") or 0
    charged = _integer(obj, "amount") or order.total
    refunded = max(refunded, order.refunded_amount)
    order.refunded_amount = min(refunded, charged)
    fully = order.refunded_amount >= charged
    order.status = OrderStatus.refunded if fully else OrderStatus.partially_refunded
    session.add(order)
    return events.OrderRefunded(
        order_id=order.id,
        order_number=order.number,
        user_id=order.user_id,
        email=order.email,
        currency=order.currency,
        refunded_amount=order.refunded_amount,
        fully_refunded=fully,
    )


def handle_event(session: Session, event: payments.WebhookEvent) -> str:
    """Apply a verified Stripe event. Returns "processed", "duplicate" or "ignored".

    The event id is stored in the same transaction as the changes, so a crash re-delivers
    the event and a repeated delivery changes nothing.
    """
    if event.type not in HANDLED_EVENTS:
        return "ignored"
    inserted = session.execute(
        pg_insert(StripeEvent)
        .values(id=event.id, type=event.type, received_at=service.now())
        .on_conflict_do_nothing()
        .returning(col(StripeEvent.id))
    ).first()
    if inserted is None:
        session.rollback()
        return "duplicate"

    paid: events.OrderPaid | None = None
    refunded: events.OrderRefunded | None = None
    obj = event.object
    if event.type == "charge.refunded":
        refunded = _handle_charge_refunded(session, obj)
    else:
        order = _find_order(session, obj)
        if order is None:
            logger.warning("%s for an unknown order: ignored", event.type)
        elif event.type in (
            "checkout.session.completed",
            "checkout.session.async_payment_succeeded",
        ):
            if _text(obj, "payment_status") == "unpaid":
                # Delayed payment method: the money comes with async_payment_succeeded.
                order.stripe_payment_intent_id = (
                    _payment_intent_id(obj) or order.stripe_payment_intent_id
                )
                session.add(order)
            else:
                paid = _mark_paid(session, order, obj, service.now())
        elif order.status == OrderStatus.pending:  # expired / async_payment_failed
            release(session, order, OrderStatus.expired)
            session.add(order)
    session.commit()
    if paid is not None:
        events.emit_order_paid(paid)
    if refunded is not None:
        events.emit_order_refunded(refunded)
    return "processed"


# --- housekeeping ---


def expire_stale_orders(session: Session) -> int:
    """Mark pending orders whose session ended long ago as expired and drop their holds.

    Stripe sends `checkout.session.expired` itself; this is the safety net for a missed
    webhook. Returns the number of orders expired.
    """
    cutoff = service.now() - EXPIRE_GRACE
    stale = session.exec(
        select(Order)
        .where(Order.status == OrderStatus.pending, col(Order.expires_at) < cutoff)
        .with_for_update(skip_locked=True)
    ).all()
    for order in stale:
        release(session, order, OrderStatus.expired)
        session.add(order)
    session.commit()
    return len(stale)


# --- reading orders ---


def _lines_of(session: Session, order_id: uuid.UUID) -> list[OrderLinePublic]:
    rows = session.exec(
        select(OrderLine)
        .where(OrderLine.order_id == order_id)
        .order_by(col(OrderLine.title), col(OrderLine.sku))
    ).all()
    return [OrderLinePublic.model_validate(row, from_attributes=True) for row in rows]


def to_order_public(session: Session, order: Order) -> OrderPublic:
    return OrderPublic.model_validate(
        order, update={"lines": _lines_of(session, order.id)}
    )


def to_order_admin(session: Session, order: Order) -> OrderAdmin:
    return OrderAdmin.model_validate(
        order, update={"lines": _lines_of(session, order.id)}
    )


def _summaries(session: Session, orders: list[Order]) -> list[OrderSummary]:
    counts: dict[uuid.UUID, int] = {}
    if orders:
        counts = {
            order_id: int(total)
            for order_id, total in session.exec(
                select(OrderLine.order_id, func.sum(OrderLine.quantity))
                .where(col(OrderLine.order_id).in_([o.id for o in orders]))
                .group_by(col(OrderLine.order_id))
            )
        }
    return [
        OrderSummary(
            id=o.id,
            number=o.number,
            status=o.status,
            email=o.email,
            currency=o.currency,
            total=o.total,
            item_count=counts.get(o.id, 0),
            created_at=o.created_at,
            paid_at=o.paid_at,
        )
        for o in orders
    ]


def list_my_orders(
    session: Session, user: User, *, skip: int, limit: int
) -> OrdersPublic:
    """The user's orders that were paid (abandoned and expired checkouts are not shown)."""
    where = (
        Order.user_id == user.id,
        col(Order.status).in_(
            [
                OrderStatus.paid,
                OrderStatus.fulfilled,
                OrderStatus.refunded,
                OrderStatus.partially_refunded,
            ]
        ),
    )
    count = session.exec(select(func.count()).select_from(Order).where(*where)).one()
    orders = session.exec(
        select(Order)
        .where(*where)
        .order_by(col(Order.created_at).desc())
        .offset(skip)
        .limit(limit)
    ).all()
    return OrdersPublic(data=_summaries(session, list(orders)), count=count)


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Order not found")


def get_order_for_user(session: Session, number: str, user: User) -> Order:
    """The order if the user owns it or is an admin; 404 otherwise (no hint it exists)."""
    order = session.exec(select(Order).where(Order.number == number.upper())).first()
    if order is None or not (
        order.user_id == user.id or has_role(user, UserRole.admin)
    ):
        raise _not_found()
    return order


def get_order_by_token(session: Session, token: str) -> Order:
    order = session.exec(
        select(Order).where(Order.access_token_hash == hash_token(token))
    ).first()
    if order is None:
        raise _not_found()
    return order


def checkout_status(session: Session, session_id: str) -> CheckoutStatus:
    order = session.exec(
        select(Order).where(Order.stripe_session_id == session_id)
    ).first()
    if order is None:
        raise _not_found()
    return CheckoutStatus(
        status=order.status,
        order_number=order.number,
        currency=order.currency,
        total=order.total,
    )


def list_orders_admin(
    session: Session,
    *,
    skip: int,
    limit: int,
    status: OrderStatus | None = None,
    q: str | None = None,
    currency: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
) -> OrdersPublic:
    conditions: list[ColumnElement[bool]] = []
    if status is not None:
        conditions.append(col(Order.status) == status)
    if currency:
        conditions.append(col(Order.currency) == money.normalize_currency(currency))
    if q:
        needle = f"%{q.strip().lower()}%"
        conditions.append(
            col(Order.number).ilike(needle) | col(Order.email).ilike(needle)
        )
    if created_from is not None:
        conditions.append(col(Order.created_at) >= created_from)
    if created_to is not None:
        conditions.append(col(Order.created_at) < created_to)
    count = session.exec(
        select(func.count()).select_from(Order).where(*conditions)
    ).one()
    orders = session.exec(
        select(Order)
        .where(*conditions)
        .order_by(col(Order.created_at).desc(), col(Order.id))
        .offset(skip)
        .limit(limit)
    ).all()
    return OrdersPublic(data=_summaries(session, list(orders)), count=count)


def get_order_admin(session: Session, number: str) -> Order:
    order = session.exec(select(Order).where(Order.number == number.upper())).first()
    if order is None:
        raise _not_found()
    return order
