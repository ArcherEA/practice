"""Checkout: validation, price snapshot, shipping, holds, availability and rate limit."""

import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlmodel import Session, col, select

from app.core.config import settings
from app.core.db import engine
from app.modules.commerce import orders, payments, service
from app.modules.commerce.models import Order, OrderLine, OrderStatus, StockHold
from app.modules.commerce.order_schemas import CheckoutCreate, CheckoutLine
from tests.modules.commerce.conftest import Hooks
from tests.modules.commerce.fake_payments import FakePayments
from tests.modules.commerce.helpers import (
    ADMIN,
    BASE,
    future,
    make_product,
    make_variant,
    ok,
    sellable_product,
    set_price,
    upload_product_file,
)
from tests.utils.files import Headers, MakeUser
from tests.utils.storage import FakeStorage


def line(variant: dict[str, Any], quantity: int = 1, **extra: Any) -> dict[str, Any]:
    return {"variant_id": variant["id"], "quantity": quantity, **extra}


def checkout(
    client: TestClient,
    lines: list[dict[str, Any]],
    *,
    currency: str = "usd",
    headers: Headers | None = None,
) -> Any:
    return client.post(
        f"{BASE}/checkout",
        json={"currency": currency, "lines": lines},
        headers=headers or {},
    )


def order_row(db: Session, number: str) -> Order:
    db.expire_all()
    return db.exec(select(Order).where(Order.number == number)).one()


def public_variant(client: TestClient, product: dict[str, Any]) -> dict[str, Any]:
    detail = ok(client.get(f"{BASE}/products/{product['slug']}"))
    variant: dict[str, Any] = detail["variants"][0]
    return variant


def digital_product(
    client: TestClient, storage: FakeStorage, admin: Headers, amount: int = 900
) -> tuple[dict[str, Any], dict[str, Any]]:
    product = make_product(client, admin, "digital")
    file = upload_product_file(client, storage, admin)
    variant = make_variant(client, admin, product["id"], file_id=file["id"])
    ok(set_price(client, admin, variant["id"], "usd", amount))
    ok(client.post(f"{ADMIN}/products/{product['id']}/publish", headers=admin))
    return product, variant


def service_product(
    client: TestClient, admin: Headers, *, capacity: int = 2, amount: int = 5000
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    product = make_product(client, admin, "service")
    variant = make_variant(client, admin, product["id"])
    ok(set_price(client, admin, variant["id"], "usd", amount))
    ok(client.post(f"{ADMIN}/products/{product['id']}/publish", headers=admin))
    start = future(72)
    slot = ok(
        client.post(
            f"{ADMIN}/products/{product['id']}/slots",
            headers=admin,
            json={
                "starts_at": start.isoformat(),
                "ends_at": (start + timedelta(hours=1)).isoformat(),
                "capacity": capacity,
            },
        )
    )
    return product, variant, slot


# --- happy path, prices and snapshot ---


def test_guest_checkout_uses_our_prices_and_snapshots_the_order(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    db: Session,
) -> None:
    product, variant = sellable_product(commerce_client, admin, stock=5, amount=1999)
    ok(set_price(commerce_client, admin, variant["id"], "eur", 1700))

    # Whatever the client claims about prices is not even part of the request body.
    body = checkout(commerce_client, [line(variant, 2)], currency="EUR")
    result = ok(body)
    assert result["checkout_url"].startswith("https://checkout.stripe.test/")
    assert result["order_number"].startswith("ORD-")

    request = gateway.last
    assert request.currency == "eur"
    assert [(i.unit_amount, i.quantity) for i in request.items] == [(1700, 2)]
    assert request.customer_email is None  # guest: Stripe asks for it
    assert request.expires_at - datetime.now(UTC) >= timedelta(minutes=30)

    order = order_row(db, result["order_number"])
    assert order.status == OrderStatus.pending and order.user_id is None
    assert (order.subtotal, order.shipping, order.total) == (3400, 450, 3850)
    assert (
        order.currency == "eur" and order.stripe_session_id == gateway.last_session_id
    )
    stored = db.exec(select(OrderLine).where(OrderLine.order_id == order.id)).one()
    assert stored.unit_price == 1700 and stored.quantity == 2
    assert stored.title == product["title"] and stored.sku == variant["sku"]

    # An admin price change later does not touch the order.
    ok(set_price(commerce_client, admin, variant["id"], "eur", 9999))
    db.expire_all()
    assert (
        db.exec(select(OrderLine).where(OrderLine.order_id == order.id))
        .one()
        .unit_price
        == 1700
    )
    assert order_row(db, order.number).total == 3850


def test_logged_in_checkout_links_the_account(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    make_user: MakeUser,
    db: Session,
) -> None:
    _, variant = sellable_product(commerce_client, admin, stock=5)
    user, headers = make_user()
    number = ok(checkout(commerce_client, [line(variant)], headers=headers))[
        "order_number"
    ]
    order = order_row(db, number)
    assert order.user_id == user.id and order.email == user.email
    assert gateway.last.customer_email == user.email
    # A stale or broken token never blocks a guest checkout.
    bad = {"Authorization": "Bearer not-a-token"}
    ok(checkout(commerce_client, [line(variant)], headers=bad))


def test_same_variant_twice_is_merged(
    commerce_client: TestClient, admin: Headers, gateway: FakePayments
) -> None:
    product, variant = sellable_product(commerce_client, admin, stock=5)
    ok(checkout(commerce_client, [line(variant, 2), line(variant, 1)]))
    assert [i.quantity for i in gateway.last.items] == [3]
    assert public_variant(commerce_client, product)["stock"] == 2


# --- shipping ---


def test_shipping_only_when_there_are_physical_items(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    storage: FakeStorage,
    db: Session,
) -> None:
    _, digital = digital_product(commerce_client, storage, admin, amount=900)
    _, physical = sellable_product(commerce_client, admin, stock=5, amount=2000)

    only_digital = ok(checkout(commerce_client, [line(digital)]))
    assert gateway.last.shipping_amount is None
    assert order_row(db, only_digital["order_number"]).shipping == 0

    mixed = ok(checkout(commerce_client, [line(digital), line(physical, 2)]))
    assert gateway.last.shipping_amount == 500
    assert gateway.last.shipping_countries == tuple(settings.SHIPPING_COUNTRIES)
    order = order_row(db, mixed["order_number"])
    assert (order.subtotal, order.shipping, order.total) == (4900, 500, 5400)

    # Params sent to Stripe: address collection and the flat rate appear only with shipping.
    with_shipping = payments.build_session_params(gateway.last)
    assert with_shipping["shipping_options"][0]["shipping_rate_data"][
        "fixed_amount"
    ] == {  # type: ignore[typeddict-item,index] # plain dict in the test
        "amount": 500,
        "currency": "usd",
    }
    assert "shipping_address_collection" in with_shipping
    assert with_shipping["metadata"]["order_id"] == str(order.id)  # type: ignore[typeddict-item,index] # plain dict in the test
    gateway.requests.clear()
    ok(checkout(commerce_client, [line(digital)]))
    plain = payments.build_session_params(gateway.last)
    assert (
        "shipping_options" not in plain and "shipping_address_collection" not in plain
    )


def test_physical_without_a_configured_rate_ships_free(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, variant = sellable_product(commerce_client, admin, stock=5)
    monkeypatch.setattr(settings, "SHIPPING_FLAT_RATES", {})
    ok(checkout(commerce_client, [line(variant)]))
    assert gateway.last.shipping_amount == 0  # address still collected


# --- validation ---


def test_validation_errors(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    storage: FakeStorage,
) -> None:
    product, variant = sellable_product(commerce_client, admin, stock=5)
    _, digital = digital_product(commerce_client, storage, admin)
    svc, svc_variant, slot = service_product(commerce_client, admin)

    assert checkout(commerce_client, [line(variant)], currency="xyz").status_code == 422
    assert checkout(commerce_client, []).status_code == 422
    assert checkout(commerce_client, [line(variant, 0)]).status_code == 422
    assert checkout(commerce_client, [line(variant, 11)]).status_code == 422
    # a download is bought once
    assert checkout(commerce_client, [line(digital, 2)]).status_code == 422
    # a service needs a slot; others must not have one
    assert checkout(commerce_client, [line(svc_variant)]).status_code == 422
    assert (
        checkout(commerce_client, [line(variant, slot_id=slot["id"])]).status_code
        == 422
    )
    assert gateway.requests == []
    assert svc["id"] and product["id"]


def test_conflicts_list_the_problem_lines(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    db: Session,
) -> None:
    _, good = sellable_product(commerce_client, admin, stock=5, amount=1000)
    draft, draft_variant = sellable_product(commerce_client, admin, publish=False)
    _, usd_only = sellable_product(commerce_client, admin, stock=5)
    _, changed = sellable_product(commerce_client, admin, stock=5, amount=1000)
    _, low = sellable_product(commerce_client, admin, stock=2)
    _, sold_out = sellable_product(commerce_client, admin, stock=0)
    _, svc_variant, slot = service_product(commerce_client, admin)
    _, other_variant, other_slot = service_product(commerce_client, admin)
    ok(set_price(commerce_client, admin, good["id"], "eur", 900))

    response = checkout(
        commerce_client,
        [
            line(good, expected_price=900),
            line(draft_variant),
            line(usd_only),
            line(changed, expected_price=800),
            line(low, 3),
            line(sold_out),
            line(svc_variant, slot_id=other_slot["id"]),  # slot of another product
            line(other_variant, slot_id=slot["id"]),
            line({"id": str(uuid.uuid4())}),
        ],
        currency="eur",
    )
    assert response.status_code == 409
    problems = {
        (p["variant_id"], p["slot_id"]): p for p in response.json()["detail"]["lines"]
    }
    # the line that is fine is not listed; nothing was reserved or sent to Stripe
    assert (good["id"], None) not in problems
    assert gateway.requests == []
    assert problems[(draft_variant["id"], None)]["reason"] == "unavailable"
    assert problems[(usd_only["id"], None)]["reason"] == "unavailable"  # no EUR price

    usd = checkout(
        commerce_client,
        [
            line(good, expected_price=1000),
            line(changed, expected_price=800),
            line(low, 3),
            line(sold_out),
            line(svc_variant, slot_id=other_slot["id"]),
        ],
    )
    assert usd.status_code == 409
    by_variant = {
        (p["variant_id"], p["slot_id"]): p for p in usd.json()["detail"]["lines"]
    }
    assert by_variant[(changed["id"], None)]["reason"] == "price_changed"
    assert by_variant[(changed["id"], None)]["current_price"] == 1000
    assert by_variant[(low["id"], None)]["reason"] == "insufficient_stock"
    assert by_variant[(low["id"], None)]["available"] == 2
    assert by_variant[(sold_out["id"], None)]["reason"] == "sold_out"
    assert (
        by_variant[(svc_variant["id"], other_slot["id"])]["reason"]
        == "slot_unavailable"
    )
    assert (good["id"], None) not in by_variant
    assert (
        db.exec(
            select(StockHold).where(col(StockHold.variant_id) == uuid.UUID(good["id"]))
        ).first()
        is None
    )


def test_past_and_inactive_slots_are_refused(
    commerce_client: TestClient, admin: Headers, gateway: FakePayments
) -> None:
    _, variant, slot = service_product(commerce_client, admin)
    ok(
        commerce_client.patch(
            f"{ADMIN}/slots/{slot['id']}", headers=admin, json={"is_active": False}
        )
    )
    response = checkout(commerce_client, [line(variant, slot_id=slot["id"])])
    assert response.status_code == 409
    assert response.json()["detail"]["lines"][0]["reason"] == "slot_unavailable"


# --- availability and holds ---


def test_holds_reduce_the_public_stock_and_expire_by_time(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    product, variant = sellable_product(commerce_client, admin, stock=3)
    assert public_variant(commerce_client, product)["stock"] == 3
    ok(checkout(commerce_client, [line(variant, 2)]))
    after = public_variant(commerce_client, product)
    assert after["stock"] == 1 and after["available"] is True
    listing = ok(commerce_client.get(f"{BASE}/products", params={"limit": 100}))
    assert next(p for p in listing["data"] if p["id"] == product["id"])["available"]

    ok(checkout(commerce_client, [line(variant, 1)]))
    sold_out = public_variant(commerce_client, product)
    assert sold_out["stock"] == 0 and sold_out["available"] is False
    assert checkout(commerce_client, [line(variant)]).status_code == 409
    listing = ok(commerce_client.get(f"{BASE}/products", params={"limit": 100}))
    assert not next(p for p in listing["data"] if p["id"] == product["id"])["available"]

    # No webhook ever arrives: after the hold time the stock is back for sale.
    later = datetime.now(UTC) + timedelta(hours=2)
    monkeypatch.setattr(service, "now", lambda: later)
    assert public_variant(commerce_client, product)["stock"] == 3
    ok(checkout(commerce_client, [line(variant, 3)]))


def test_slot_capacity_counts_holds_and_sold_seats(
    commerce_client: TestClient, admin: Headers, gateway: FakePayments
) -> None:
    product, variant, slot = service_product(commerce_client, admin, capacity=2)

    def remaining() -> int:
        detail = ok(commerce_client.get(f"{BASE}/products/{product['slug']}"))
        slots = detail["slots"]
        return int(slots[0]["remaining"]) if slots else 0  # full slots are not listed

    assert remaining() == 2
    ok(checkout(commerce_client, [line(variant, 1, slot_id=slot["id"])]))
    assert remaining() == 1
    too_many = checkout(commerce_client, [line(variant, 2, slot_id=slot["id"])])
    assert too_many.status_code == 409
    problem = too_many.json()["detail"]["lines"][0]
    assert problem["reason"] == "insufficient_stock" and problem["available"] == 1
    ok(checkout(commerce_client, [line(variant, 1, slot_id=slot["id"])]))
    assert remaining() == 0
    # a fully booked slot disappears; the service has no bookable slot left
    detail = ok(commerce_client.get(f"{BASE}/products/{product['slug']}"))
    assert detail["slots"] == [] and detail["variants"][0]["available"] is False
    assert (
        checkout(commerce_client, [line(variant, slot_id=slot["id"])]).status_code
        == 409
    )


def test_two_buyers_race_for_the_last_item(
    commerce_client: TestClient, admin: Headers, db: Session
) -> None:
    """Two real database sessions reserve the last unit at the same moment: one wins."""
    _, variant = sellable_product(commerce_client, admin, stock=1)
    results: list[str] = []
    barrier = threading.Barrier(2)
    guard = threading.Lock()

    def buyer(name: str) -> None:
        data = CheckoutCreate(
            currency="usd",
            lines=[CheckoutLine(variant_id=uuid.UUID(variant["id"]), quantity=1)],
        )
        with Session(engine) as session:
            barrier.wait()
            try:
                orders.reserve(session, user=None, key=f"ip:race-{name}", data=data)
                outcome = "won"
            except HTTPException as error:
                outcome = f"lost-{error.status_code}"
        with guard:
            results.append(outcome)

    threads = [threading.Thread(target=buyer, args=(n,)) for n in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sorted(results) == ["lost-409", "won"]
    holds = db.exec(
        select(StockHold).where(col(StockHold.variant_id) == uuid.UUID(variant["id"]))
    ).all()
    assert len(holds) == 1 and holds[0].quantity == 1


def test_many_buyers_never_oversell(
    commerce_client: TestClient, admin: Headers
) -> None:
    _, variant = sellable_product(commerce_client, admin, stock=3)
    results: list[str] = []
    barrier = threading.Barrier(8)
    guard = threading.Lock()

    def buyer(index: int) -> None:
        data = CheckoutCreate(
            currency="usd",
            lines=[CheckoutLine(variant_id=uuid.UUID(variant["id"]), quantity=1)],
        )
        with Session(engine) as session:
            barrier.wait()
            try:
                orders.reserve(session, user=None, key=f"ip:many-{index}", data=data)
                outcome = "won"
            except HTTPException:
                outcome = "lost"
        with guard:
            results.append(outcome)

    threads = [threading.Thread(target=buyer, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert results.count("won") == 3 and results.count("lost") == 5


# --- Stripe problems ---


def test_stripe_not_configured_answers_503(
    commerce_client: TestClient,
    admin: Headers,
    monkeypatch: pytest.MonkeyPatch,
    db: Session,
) -> None:
    _, variant = sellable_product(commerce_client, admin, stock=5)
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", None)
    before = len(db.exec(select(Order)).all())
    response = checkout(commerce_client, [line(variant)])  # the real gateway
    assert response.status_code == 503
    assert "not configured" in response.json()["detail"]
    db.expire_all()
    assert len(db.exec(select(Order)).all()) == before


def test_stripe_errors_cancel_the_order_and_free_the_stock(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    db: Session,
) -> None:
    product, variant = sellable_product(commerce_client, admin, stock=1)
    gateway.error = payments.PaymentError(503, "The payment provider is down")
    response = checkout(commerce_client, [line(variant)])
    assert (
        response.status_code == 503 and "payment provider" in response.json()["detail"]
    )
    gateway.error = payments.PaymentError(502, "The payment provider returned an error")
    assert checkout(commerce_client, [line(variant)]).status_code == 502
    gateway.error = None
    gateway.crash = True  # anything unexpected is a 502, never a stack trace
    crashed = checkout(commerce_client, [line(variant)])
    assert crashed.status_code == 502 and "Traceback" not in crashed.text
    gateway.crash = False
    assert public_variant(commerce_client, product)["stock"] == 1
    ok(checkout(commerce_client, [line(variant)]))
    cancelled = db.exec(
        select(Order).where(Order.status == OrderStatus.cancelled)
    ).all()
    assert len(cancelled) >= 3


# --- rate limit ---


def test_checkout_rate_limit_per_user_and_ip(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    make_user: MakeUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, variant = sellable_product(commerce_client, admin, stock=500)
    monkeypatch.setattr(settings, "CHECKOUTS_PER_HOUR", 2)
    _, first = make_user()
    _, second = make_user()
    for _ in range(2):
        ok(checkout(commerce_client, [line(variant)], headers=first))
    limited = checkout(commerce_client, [line(variant)], headers=first)
    assert limited.status_code == 429 and "Too many" in limited.json()["detail"]
    ok(checkout(commerce_client, [line(variant)], headers=second))  # own counter
    # guests are counted by IP address: a client with its own address has its own counter
    ip = f"198.51.100.{uuid.uuid4().int % 250 + 1}"
    guest = TestClient(commerce_client.app, client=(ip, 50000))
    ok(checkout(guest, [line(variant)]))
    ok(checkout(guest, [line(variant)]))
    assert checkout(guest, [line(variant)]).status_code == 429
    # superusers are exempt
    superuser, headers = make_user(superuser=True)
    assert superuser.is_superuser
    for _ in range(3):
        ok(checkout(commerce_client, [line(variant)], headers=headers))


def test_hooks_fixture_starts_empty(hooks: Hooks) -> None:
    assert hooks.paid == [] and hooks.refunded == []
