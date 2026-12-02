"""Stripe webhook (signature, idempotency, every event) and the order read APIs."""

import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.core.config import settings
from app.modules.commerce import orders, service
from app.modules.commerce.models import (
    Order,
    OrderStatus,
    StockHold,
    StripeEvent,
    Variant,
)
from tests.modules.commerce.conftest import Hooks
from tests.modules.commerce.fake_payments import (
    FakePayments,
    event_payload,
    send_event,
    session_object,
    sign,
)
from tests.modules.commerce.helpers import ADMIN, BASE, ok, sellable_product
from tests.modules.commerce.test_checkout import (
    checkout,
    line,
    order_row,
    public_variant,
    service_product,
)
from tests.utils.files import Headers, MakeUser

WEBHOOK = f"{BASE}/stripe/webhook"


def start(
    client: TestClient,
    gateway: FakePayments,
    admin: Headers,
    *,
    stock: int = 5,
    quantity: int = 1,
    headers: Headers | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """A pending order for a physical product: (product, variant, order number)."""
    product, variant = sellable_product(client, admin, stock=stock, amount=2000)
    number = ok(checkout(client, [line(variant, quantity)], headers=headers))[
        "order_number"
    ]
    return product, variant, number


def stock_of(db: Session, variant: dict[str, Any]) -> int | None:
    db.expire_all()
    row = db.exec(select(Variant).where(Variant.sku == variant["sku"])).one()
    return row.stock


def holds_of(db: Session, order: Order) -> list[StockHold]:
    db.expire_all()
    return list(db.exec(select(StockHold).where(StockHold.order_id == order.id)))


# --- signature ---


def test_signature_is_verified_on_the_raw_body(
    commerce_client: TestClient, gateway: FakePayments
) -> None:
    payload = event_payload("some.unknown.event", {"id": "x"})
    good = {"Stripe-Signature": sign(payload)}
    assert (
        commerce_client.post(WEBHOOK, content=payload, headers=good).status_code == 200
    )
    # no header, garbage header, wrong secret, tampered body, stale timestamp: all 400
    assert commerce_client.post(WEBHOOK, content=payload).status_code == 400
    bad_headers = [
        {"Stripe-Signature": "t=1,v1=abc"},
        {"Stripe-Signature": sign(payload, secret="whsec_other")},
        {"Stripe-Signature": sign(payload, timestamp=int(time.time()) - 3600)},
        {"Stripe-Signature": "nonsense"},
    ]
    for headers in bad_headers:
        response = commerce_client.post(WEBHOOK, content=payload, headers=headers)
        assert response.status_code == 400, headers
    tampered = payload.replace(b"some.unknown.event", b"checkout.session.completed")
    assert (
        commerce_client.post(WEBHOOK, content=tampered, headers=good).status_code == 400
    )
    # validly signed but not an event
    junk = json.dumps({"hello": "world"}).encode()
    response = commerce_client.post(
        WEBHOOK, content=junk, headers={"Stripe-Signature": sign(junk)}
    )
    assert response.status_code == 400
    not_json = b"not json"
    response = commerce_client.post(
        WEBHOOK, content=not_json, headers={"Stripe-Signature": sign(not_json)}
    )
    assert response.status_code == 400


def test_webhook_without_a_secret_is_503(
    commerce_client: TestClient,
    gateway: FakePayments,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", None)
    payload = event_payload("charge.refunded", {})
    response = commerce_client.post(
        WEBHOOK, content=payload, headers={"Stripe-Signature": sign(payload)}
    )
    assert response.status_code == 503


def test_unknown_events_are_ignored_with_200(
    commerce_client: TestClient, gateway: FakePayments, db: Session
) -> None:
    response = send_event(
        commerce_client, "customer.created", {"id": "cus_1"}, event_id="evt_unknown_1"
    )
    assert response.status_code == 200 and response.json() == {"result": "ignored"}
    assert db.get(StripeEvent, "evt_unknown_1") is None


# --- payment ---


def test_payment_marks_the_order_paid_once(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    hooks: Hooks,
    db: Session,
) -> None:
    product, variant, number = start(
        commerce_client, gateway, admin, stock=5, quantity=2
    )
    assert public_variant(commerce_client, product)["stock"] == 3
    obj = session_object(gateway, shipping=True, amount_total=4500)

    first = send_event(
        commerce_client, "checkout.session.completed", obj, event_id="evt_paid_1"
    )
    assert first.status_code == 200 and first.json() == {"result": "processed"}
    order = order_row(db, number)
    assert order.status == OrderStatus.paid and order.paid_at is not None
    assert order.email == "buyer@example.com"
    assert (
        order.shipping_address is not None
        and order.shipping_address["name"] == "Ada Buyer"
    )
    assert order.stripe_payment_intent_id == f"pi_test_{number}"
    assert holds_of(db, order) == []
    assert stock_of(db, variant) == 3  # sold units are gone from stock for good
    assert public_variant(commerce_client, product)["stock"] == 3

    # exactly one event for 028, with the plain token; only its hash is stored
    assert len(hooks.paid) == 1
    event = hooks.paid[0]
    assert event.order_number == number and event.email == "buyer@example.com"
    assert event.access_token and event.access_token != order.access_token_hash
    assert order.access_token_hash == orders.hash_token(event.access_token)

    # the same event again, and the same payment under a new event id: nothing changes
    again = send_event(
        commerce_client, "checkout.session.completed", obj, event_id="evt_paid_1"
    )
    assert again.json() == {"result": "duplicate"}
    other = send_event(
        commerce_client, "checkout.session.completed", obj, event_id="evt_paid_2"
    )
    assert other.status_code == 200
    assert stock_of(db, variant) == 3
    assert len(hooks.paid) == 1
    assert db.get(StripeEvent, "evt_paid_1") is not None


def test_guest_token_gives_access_and_wrong_tokens_are_404(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    hooks: Hooks,
    make_user: MakeUser,
) -> None:
    _, _, number = start(commerce_client, gateway, admin)
    send_event(commerce_client, "checkout.session.completed", session_object(gateway))
    token = hooks.paid[0].access_token
    assert token

    order = ok(commerce_client.get(f"{BASE}/orders/by-token/{token}"))
    assert order["number"] == number and order["status"] == "paid"
    assert (
        order["lines"][0]["unit_price"] == 2000 and order["lines"][0]["quantity"] == 1
    )
    assert "access_token_hash" not in order and "stripe_session_id" not in order
    for wrong in (token[:-1] + "x", "nope", token.upper()):
        assert commerce_client.get(f"{BASE}/orders/by-token/{wrong}").status_code == 404
    # a guest order cannot be read by number without logging in
    assert commerce_client.get(f"{BASE}/orders/{number}").status_code == 401
    _, other = make_user()
    assert (
        commerce_client.get(f"{BASE}/orders/{number}", headers=other).status_code == 404
    )


def test_logged_in_order_flow_and_access_rules(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    hooks: Hooks,
    make_user: MakeUser,
) -> None:
    owner, owner_headers = make_user()
    _, stranger = make_user()
    _, _, number = start(commerce_client, gateway, admin, headers=owner_headers)
    unpaid = ok(commerce_client.get(f"{BASE}/orders", headers=owner_headers))
    assert (
        unpaid["count"] == 0
    )  # a checkout that is not paid yet is not an order to show
    send_event(
        commerce_client,
        "checkout.session.completed",
        session_object(gateway, email="someone-else@example.com"),
    )
    assert hooks.paid[0].access_token is None and hooks.paid[0].user_id == owner.id

    mine = ok(commerce_client.get(f"{BASE}/orders", headers=owner_headers))
    assert mine["count"] == 1 and mine["data"][0]["number"] == number
    assert mine["data"][0]["item_count"] == 1 and mine["data"][0]["status"] == "paid"
    detail = ok(commerce_client.get(f"{BASE}/orders/{number}", headers=owner_headers))
    assert detail["total"] == 2500 and detail["shipping"] == 500
    assert detail["lines"][0]["product_type"] == "physical"
    assert (
        commerce_client.get(
            f"{BASE}/orders/{number.lower()}", headers=owner_headers
        ).status_code
        == 200
    )
    assert (
        commerce_client.get(f"{BASE}/orders/{number}", headers=stranger).status_code
        == 404
    )
    assert (
        commerce_client.get(
            f"{BASE}/orders/ORD-NOSUCH", headers=owner_headers
        ).status_code
        == 404
    )
    assert (
        commerce_client.get(f"{BASE}/orders/{number}", headers=admin).status_code == 200
    )
    assert commerce_client.get(f"{BASE}/orders").status_code == 401
    assert ok(commerce_client.get(f"{BASE}/orders", headers=stranger))["count"] == 0


def test_checkout_status_for_the_success_page(
    commerce_client: TestClient, admin: Headers, gateway: FakePayments
) -> None:
    _, _, number = start(commerce_client, gateway, admin)
    url = f"{BASE}/checkout/{gateway.last_session_id}/status"
    pending = ok(commerce_client.get(url))
    assert pending == {
        "status": "pending",
        "order_number": number,
        "currency": "usd",
        "total": 2500,
    }
    send_event(commerce_client, "checkout.session.completed", session_object(gateway))
    assert ok(commerce_client.get(url))["status"] == "paid"
    assert (
        commerce_client.get(f"{BASE}/checkout/cs_test_unknown/status").status_code
        == 404
    )


def test_async_payment_methods(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    hooks: Hooks,
    db: Session,
) -> None:
    _, variant, number = start(commerce_client, gateway, admin, stock=4)
    unpaid = session_object(gateway, payment_status="unpaid")
    send_event(commerce_client, "checkout.session.completed", unpaid)
    order = order_row(db, number)
    assert order.status == OrderStatus.pending and hooks.paid == []
    assert (
        len(holds_of(db, order)) == 1
    )  # still reserved while the bank transfer is on its way
    send_event(
        commerce_client,
        "checkout.session.async_payment_succeeded",
        session_object(gateway),
    )
    assert order_row(db, number).status == OrderStatus.paid
    assert stock_of(db, variant) == 3 and len(hooks.paid) == 1


def test_failed_and_expired_sessions_release_the_holds(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    hooks: Hooks,
    db: Session,
) -> None:
    product, variant, number = start(commerce_client, gateway, admin, stock=1)
    assert public_variant(commerce_client, product)["stock"] == 0
    send_event(
        commerce_client,
        "checkout.session.expired",
        session_object(gateway, payment_status="unpaid"),
    )
    order = order_row(db, number)
    assert order.status == OrderStatus.expired and holds_of(db, order) == []
    assert public_variant(commerce_client, product)["stock"] == 1
    assert stock_of(db, variant) == 1 and hooks.paid == []

    number2 = ok(checkout(commerce_client, [line(variant)]))["order_number"]
    send_event(
        commerce_client,
        "checkout.session.async_payment_failed",
        session_object(gateway, payment_status="unpaid"),
    )
    assert order_row(db, number2).status == OrderStatus.expired

    # a late "expired" never undoes a payment
    number3 = ok(checkout(commerce_client, [line(variant)]))["order_number"]
    obj = session_object(gateway)
    send_event(commerce_client, "checkout.session.completed", obj)
    send_event(commerce_client, "checkout.session.expired", obj)
    assert order_row(db, number3).status == OrderStatus.paid


def test_a_payment_after_the_hold_ran_out_still_counts(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    hooks: Hooks,
    db: Session,
) -> None:
    _, variant, number = start(commerce_client, gateway, admin, stock=1)
    send_event(
        commerce_client,
        "checkout.session.expired",
        session_object(gateway, payment_status="unpaid"),
    )
    assert order_row(db, number).status == OrderStatus.expired
    send_event(commerce_client, "checkout.session.completed", session_object(gateway))
    assert order_row(db, number).status == OrderStatus.paid
    assert stock_of(db, variant) == 0 and len(hooks.paid) == 1


def test_events_for_unknown_orders_are_acknowledged(
    commerce_client: TestClient, gateway: FakePayments
) -> None:
    obj = {
        "id": "cs_unknown",
        "payment_status": "paid",
        "metadata": {"order_id": "not-a-uuid"},
    }
    assert (
        send_event(commerce_client, "checkout.session.completed", obj).status_code
        == 200
    )
    obj = {
        "id": "cs_unknown",
        "metadata": {"order_id": "00000000-0000-0000-0000-000000000000"},
    }
    assert (
        send_event(commerce_client, "checkout.session.expired", obj).status_code == 200
    )
    refund = {
        "id": "ch_1",
        "payment_intent": "pi_unknown",
        "amount": 10,
        "amount_refunded": 10,
    }
    assert send_event(commerce_client, "charge.refunded", refund).status_code == 200


def test_service_seats_are_sold_and_a_refund_frees_them(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    db: Session,
) -> None:
    product, variant, slot = service_product(commerce_client, admin, capacity=2)
    ok(checkout(commerce_client, [line(variant, 2, slot_id=slot["id"])]))
    obj = session_object(gateway)
    send_event(commerce_client, "checkout.session.completed", obj)

    def seats() -> int:
        detail = ok(commerce_client.get(f"{BASE}/products/{product['slug']}"))
        return int(detail["slots"][0]["remaining"]) if detail["slots"] else 0

    assert seats() == 0  # sold, the hold is gone but the order line counts
    refund = {
        "id": "ch_s",
        "payment_intent": obj["payment_intent"],
        "amount": 10000,
        "amount_refunded": 10000,
    }
    send_event(commerce_client, "charge.refunded", refund)
    assert seats() == 2


# --- refunds ---


def test_refunds_partial_then_full(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    hooks: Hooks,
    db: Session,
) -> None:
    _, _, number = start(commerce_client, gateway, admin)
    obj = session_object(gateway)
    send_event(commerce_client, "checkout.session.completed", obj)
    charge = {"id": "ch_1", "payment_intent": obj["payment_intent"], "amount": 2500}

    send_event(commerce_client, "charge.refunded", {**charge, "amount_refunded": 1000})
    order = order_row(db, number)
    assert (
        order.status == OrderStatus.partially_refunded and order.refunded_amount == 1000
    )
    assert [(e.refunded_amount, e.fully_refunded) for e in hooks.refunded] == [
        (1000, False)
    ]

    send_event(commerce_client, "charge.refunded", {**charge, "amount_refunded": 2500})
    order = order_row(db, number)
    assert order.status == OrderStatus.refunded and order.refunded_amount == 2500
    assert hooks.refunded[-1].fully_refunded is True

    # an older, smaller refund event arriving late does not lower the refunded amount
    send_event(commerce_client, "charge.refunded", {**charge, "amount_refunded": 1000})
    assert order_row(db, number).refunded_amount == 2500


def test_refund_of_an_unpaid_order_is_ignored(
    commerce_client: TestClient, admin: Headers, gateway: FakePayments, db: Session
) -> None:
    _, _, number = start(commerce_client, gateway, admin)
    send_event(
        commerce_client,
        "charge.refunded",
        {
            "id": "ch_x",
            "amount": 2500,
            "amount_refunded": 2500,
            "metadata": {"order_id": gateway.last.order_id},
        },
    )
    assert order_row(db, number).status == OrderStatus.pending


def test_refund_found_by_order_metadata(
    commerce_client: TestClient, admin: Headers, gateway: FakePayments, db: Session
) -> None:
    _, _, number = start(commerce_client, gateway, admin)
    send_event(
        commerce_client,
        "checkout.session.completed",
        session_object(gateway, intent=None),
    )
    send_event(
        commerce_client,
        "charge.refunded",
        {
            "id": "ch_m",
            "amount": 2500,
            "amount_refunded": 2500,
            "metadata": {"order_id": gateway.last.order_id},
        },
    )
    assert order_row(db, number).status == OrderStatus.refunded


# --- housekeeping ---


def test_housekeeping_expires_old_pending_orders(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    product, variant, number = start(commerce_client, gateway, admin, stock=2)
    paid_number = ok(checkout(commerce_client, [line(variant)]))["order_number"]
    send_event(commerce_client, "checkout.session.completed", session_object(gateway))

    # not yet: the session may still be paid, and its webhook may be late
    assert orders.expire_stale_orders(db) == 0
    later = datetime.now(UTC) + timedelta(hours=3)
    monkeypatch.setattr(service, "now", lambda: later)
    assert orders.expire_stale_orders(db) >= 1
    assert order_row(db, number).status == OrderStatus.expired
    assert order_row(db, paid_number).status == OrderStatus.paid
    assert holds_of(db, order_row(db, number)) == []
    assert orders.expire_stale_orders(db) == 0
    assert product["id"]


# --- admin ---


def test_admin_order_list_filter_and_detail(
    commerce_client: TestClient,
    admin: Headers,
    gateway: FakePayments,
    make_user: MakeUser,
) -> None:
    from app.core.roles import UserRole

    _, _, number = start(commerce_client, gateway, admin)
    send_event(
        commerce_client,
        "checkout.session.completed",
        session_object(gateway, email="Findme@Example.com"),
    )
    _, _, pending_number = start(commerce_client, gateway, admin)

    url = f"{ADMIN}/orders"
    everything = ok(commerce_client.get(url, headers=admin, params={"limit": 100}))
    numbers = {o["number"] for o in everything["data"]}
    assert {number, pending_number} <= numbers  # unpaid ones are visible to admins
    paid = ok(
        commerce_client.get(
            url, headers=admin, params={"status": "paid", "q": "findme"}
        )
    )
    assert [o["number"] for o in paid["data"]] == [number] and paid["count"] == 1
    by_number = ok(
        commerce_client.get(
            url, headers=admin, params={"q": pending_number[4:8].lower()}
        )
    )
    assert pending_number in {o["number"] for o in by_number["data"]}
    assert (
        ok(
            commerce_client.get(
                url, headers=admin, params={"currency": "eur", "q": number}
            )
        )["count"]
        == 0
    )
    assert (
        commerce_client.get(url, headers=admin, params={"currency": "xyz"}).status_code
        == 422
    )
    now = datetime.now(UTC)
    window = {
        "created_from": (now - timedelta(minutes=5)).isoformat(),
        "created_to": (now + timedelta(minutes=5)).isoformat(),
        "q": number,
    }
    assert ok(commerce_client.get(url, headers=admin, params=window))["count"] == 1
    window["created_from"] = (now + timedelta(minutes=1)).isoformat()
    assert ok(commerce_client.get(url, headers=admin, params=window))["count"] == 0

    detail = ok(commerce_client.get(f"{url}/{number}", headers=admin))
    assert detail["stripe_session_id"] and detail["stripe_payment_intent_id"]
    assert detail["lines"][0]["sku"]
    assert commerce_client.get(f"{url}/ORD-NOSUCH", headers=admin).status_code == 404

    for role in (UserRole.member, UserRole.moderator, UserRole.editor):
        _, headers = make_user(role)
        assert commerce_client.get(url, headers=headers).status_code == 403
        assert (
            commerce_client.get(f"{url}/{number}", headers=headers).status_code == 403
        )
    assert commerce_client.get(url).status_code == 401


def test_expire_orders_command_runs() -> None:
    from app.scripts.expire_orders import main

    assert main() >= 0
