"""A fake payment gateway and helpers to send signed Stripe webhooks (no network)."""

import hashlib
import hmac
import json
import time
import uuid
from typing import Any

from fastapi.testclient import TestClient

from app.core.config import settings
from app.modules.commerce import payments
from tests.modules.commerce.helpers import BASE

WEBHOOK_SECRET = "whsec_test_secret_for_unit_tests"


class FakePayments:
    """Replaces the Stripe gateway for checkout; webhook verification stays the real one."""

    def __init__(self) -> None:
        self.requests: list[payments.CheckoutSessionRequest] = []
        self.configured = True
        self.error: payments.PaymentError | None = None
        self.crash = False
        self.sessions: dict[str, str] = {}  # order id -> session id

    def is_configured(self) -> bool:
        return self.configured

    def create_checkout_session(
        self, request: payments.CheckoutSessionRequest
    ) -> payments.CheckoutSession:
        if self.crash:
            raise RuntimeError("boom")
        if self.error is not None:
            raise self.error
        self.requests.append(request)
        session_id = f"cs_test_{uuid.uuid4().hex[:20]}"
        self.sessions[request.order_id] = session_id
        return payments.CheckoutSession(
            id=session_id, url=f"https://checkout.stripe.test/c/{session_id}"
        )

    def construct_event(
        self, payload: bytes, signature: str | None
    ) -> payments.WebhookEvent:
        return payments.StripeGateway().construct_event(payload, signature)

    @property
    def last(self) -> payments.CheckoutSessionRequest:
        return self.requests[-1]

    @property
    def last_session_id(self) -> str:
        return self.sessions[self.last.order_id]


def sign(
    payload: bytes, secret: str = WEBHOOK_SECRET, timestamp: int | None = None
) -> str:
    ts = int(time.time()) if timestamp is None else timestamp
    signed = f"{ts}.".encode() + payload
    digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def event_payload(
    event_type: str, obj: dict[str, Any], event_id: str | None = None
) -> bytes:
    return json.dumps(
        {
            "id": event_id or f"evt_{uuid.uuid4().hex[:16]}",
            "object": "event",
            "type": event_type,
            "data": {"object": obj},
        }
    ).encode()


def send_event(
    client: TestClient,
    event_type: str,
    obj: dict[str, Any],
    *,
    event_id: str | None = None,
) -> Any:
    payload = event_payload(event_type, obj, event_id)
    return client.post(
        f"{BASE}/stripe/webhook",
        content=payload,
        headers={"Stripe-Signature": sign(payload), "Content-Type": "application/json"},
    )


def session_object(
    gateway: FakePayments,
    *,
    payment_status: str = "paid",
    email: str = "buyer@example.com",
    shipping: bool = False,
    intent: str | None = None,
    amount_total: int | None = None,
) -> dict[str, Any]:
    """A `checkout.session` as Stripe sends it for the last checkout of `gateway`."""
    request = gateway.last
    obj: dict[str, Any] = {
        "id": gateway.last_session_id,
        "object": "checkout.session",
        "payment_status": payment_status,
        "payment_intent": intent or f"pi_test_{request.order_number}",
        "customer_details": {"email": email},
        "metadata": {
            "order_id": request.order_id,
            "order_number": request.order_number,
        },
    }
    if amount_total is not None:
        obj["amount_total"] = amount_total
    if shipping:
        obj["collected_information"] = {
            "shipping_details": {
                "name": "Ada Buyer",
                "address": {"line1": "1 Main St", "city": "Berlin", "country": "DE"},
            }
        }
    return obj


def configure_stripe(monkeypatch: Any) -> None:
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_fake_key")
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
