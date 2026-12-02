"""What is still for sale: stock or seats minus what is sold or held (pure queries).

* A **variant** with `stock` set is a counter of units left: it goes down when an order is
  paid. Availability = `stock` - active holds. `stock = None` is unlimited.
* A **slot** has a fixed `capacity`. Availability = capacity - seats of sold orders - active
  holds (a fully refunded order frees its seats).
* A hold is *active* while `expires_at` is in the future, so a missed webhook cannot lock
  stock for ever.

Checkout calls `lock_variants` / `lock_slots` (``SELECT ... FOR UPDATE``) before it reads these
numbers, so two buyers can't both take the last item: the second waits for the first commit
and then sees the hold. Locks are always taken variants first, then slots, each ordered by
id, so concurrent checkouts can't deadlock.
"""

import uuid
from collections.abc import Collection, Sequence
from datetime import datetime

from sqlmodel import Session, col, func, select

from app.modules.commerce.models import (
    SOLD_STATUSES,
    Order,
    OrderLine,
    ServiceSlot,
    StockHold,
    Variant,
)


def lock_variants(
    session: Session, ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, Variant]:
    """The variants, locked until the transaction ends."""
    if not ids:
        return {}
    rows = session.exec(
        select(Variant)
        .where(col(Variant.id).in_(ids))
        .order_by(col(Variant.id))
        .with_for_update()
    ).all()
    return {row.id: row for row in rows}


def lock_slots(
    session: Session, ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, ServiceSlot]:
    """The slots, locked until the transaction ends."""
    if not ids:
        return {}
    rows = session.exec(
        select(ServiceSlot)
        .where(col(ServiceSlot.id).in_(ids))
        .order_by(col(ServiceSlot.id))
        .with_for_update()
    ).all()
    return {row.id: row for row in rows}


def held_by_variant(
    session: Session, ids: Collection[uuid.UUID], at: datetime
) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    rows = session.exec(
        select(StockHold.variant_id, func.sum(StockHold.quantity))
        .where(col(StockHold.variant_id).in_(ids), StockHold.expires_at > at)
        .group_by(col(StockHold.variant_id))
    ).all()
    return {variant_id: int(total) for variant_id, total in rows if variant_id}


def held_by_slot(
    session: Session, ids: Collection[uuid.UUID], at: datetime
) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    rows = session.exec(
        select(StockHold.slot_id, func.sum(StockHold.quantity))
        .where(col(StockHold.slot_id).in_(ids), StockHold.expires_at > at)
        .group_by(col(StockHold.slot_id))
    ).all()
    return {slot_id: int(total) for slot_id, total in rows if slot_id}


def sold_by_slot(session: Session, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    rows = session.exec(
        select(OrderLine.slot_id, func.sum(OrderLine.quantity))
        .join(Order, col(Order.id) == col(OrderLine.order_id))
        .where(col(OrderLine.slot_id).in_(ids), col(Order.status).in_(SOLD_STATUSES))
        .group_by(col(OrderLine.slot_id))
    ).all()
    return {slot_id: int(total) for slot_id, total in rows if slot_id}


def variant_remaining(stock: int | None, held: int) -> int | None:
    """Units that can still be bought; None = unlimited."""
    return None if stock is None else max(stock - held, 0)


def slot_remaining(capacity: int, sold: int, held: int) -> int:
    return max(capacity - sold - held, 0)


def remaining_for_variants(
    session: Session, variants: Sequence[Variant], at: datetime
) -> dict[uuid.UUID, int | None]:
    """Units left per variant (None = unlimited), without locking (public reads)."""
    held = held_by_variant(session, [v.id for v in variants], at)
    return {v.id: variant_remaining(v.stock, held.get(v.id, 0)) for v in variants}


def remaining_for_slots(
    session: Session, slots: Sequence[ServiceSlot], at: datetime
) -> dict[uuid.UUID, int]:
    """Seats left per slot, without locking (public reads)."""
    ids = [s.id for s in slots]
    held = held_by_slot(session, ids, at)
    sold = sold_by_slot(session, ids)
    return {
        s.id: slot_remaining(s.capacity, sold.get(s.id, 0), held.get(s.id, 0))
        for s in slots
    }
