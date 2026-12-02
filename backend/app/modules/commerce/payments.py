"""The only module that imports the Stripe SDK (D21).

The rest of the commerce code talks to the small `PaymentsGateway` interface; tests replace
it with a fake (`app.dependency_overrides[get_payments]`), so no test ever needs the network.
Every Stripe call has an explicit timeout, a bounded retry count and an idempotency key, and
Stripe's exceptions become `PaymentError` (-> HTTP 502/503 with a clear message, never a 500).
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, cast

import stripe
from stripe.params.checkout import SessionCreateParams

from app.core.config import settings

logger = logging.getLogger(__name__)

# Seconds for connecting and reading one Stripe request; one retry on network errors.
STRIPE_TIMEOUT_SECONDS = 15
STRIPE_MAX_RETRIES = 1
# How old a webhook timestamp may be (Stripe's default tolerance).
WEBHOOK_TOLERANCE_SECONDS = 300


class PaymentError(Exception):
    """A payment-provider problem, with the HTTP status the API should answer."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class InvalidWebhookError(Exception):
    """The webhook body or its signature is not valid."""


@dataclass(frozen=True)
class CheckoutLineItem:
    name: str
    unit_amount: int  # minor units
    quantity: int


@dataclass(frozen=True)
class CheckoutSessionRequest:
    order_id: str
    order_number: str
    currency: str
    items: list[CheckoutLineItem]
    success_url: str
    cancel_url: str
    expires_at: datetime
    customer_email: str | None = None
    # None = no shipping (only digital / service items); else the flat rate in minor units.
    shipping_amount: int | None = None
    shipping_countries: tuple[str, ...] = ()


@dataclass(frozen=True)
class CheckoutSession:
    id: str
    url: str


@dataclass(frozen=True)
class WebhookEvent:
    id: str
    type: str
    # `event.data.object` as plain JSON (a checkout session, a charge, ...).
    object: dict[str, object]


class PaymentsGateway(Protocol):
    def is_configured(self) -> bool: ...

    def create_checkout_session(
        self, request: CheckoutSessionRequest
    ) -> CheckoutSession: ...

    def construct_event(
        self, payload: bytes, signature: str | None
    ) -> WebhookEvent: ...


def _product_name(name: str) -> str:
    return name if len(name) <= 250 else name[:249] + "…"


def build_session_params(request: CheckoutSessionRequest) -> SessionCreateParams:
    """The Checkout Session parameters (prices are ours, never Stripe products)."""
    params: dict[str, object] = {
        "mode": "payment",
        "line_items": [
            {
                "quantity": item.quantity,
                "price_data": {
                    "currency": request.currency,
                    "unit_amount": item.unit_amount,
                    "product_data": {"name": _product_name(item.name)},
                },
            }
            for item in request.items
        ],
        "success_url": request.success_url,
        "cancel_url": request.cancel_url,
        "client_reference_id": request.order_number,
        "metadata": {
            "order_id": request.order_id,
            "order_number": request.order_number,
        },
        "payment_intent_data": {
            "metadata": {
                "order_id": request.order_id,
                "order_number": request.order_number,
            }
        },
        "expires_at": int(request.expires_at.timestamp()),
    }
    if request.customer_email:
        params["customer_email"] = request.customer_email
    if request.shipping_amount is not None:
        params["shipping_address_collection"] = {
            "allowed_countries": list(request.shipping_countries)
        }
        params["shipping_options"] = [
            {
                "shipping_rate_data": {
                    "type": "fixed_amount",
                    "display_name": "Standard shipping",
                    "fixed_amount": {
                        "amount": request.shipping_amount,
                        "currency": request.currency,
                    },
                }
            }
        ]
    # The dict follows Stripe's documented parameters; the SDK's TypedDict is only a hint.
    return cast("SessionCreateParams", params)


class StripeGateway:
    """The real gateway: Stripe Checkout over HTTPS."""

    def is_configured(self) -> bool:
        return bool(settings.STRIPE_SECRET_KEY)

    def _client(self) -> stripe.StripeClient:
        key = settings.STRIPE_SECRET_KEY
        if not key:
            raise PaymentError(503, "Payments are not configured")
        return stripe.StripeClient(
            key,
            http_client=stripe.RequestsClient(timeout=STRIPE_TIMEOUT_SECONDS),
            max_network_retries=STRIPE_MAX_RETRIES,
        )

    def create_checkout_session(
        self, request: CheckoutSessionRequest
    ) -> CheckoutSession:
        client = self._client()
        try:
            session = client.v1.checkout.sessions.create(
                build_session_params(request),
                # A retried request for the same order never creates a second session.
                {"idempotency_key": f"checkout-{request.order_id}"},
            )
        except stripe.AuthenticationError:
            logger.error("Stripe rejected the API key")
            raise PaymentError(
                502, "The payment provider rejected our credentials"
            ) from None
        except stripe.APIConnectionError, stripe.RateLimitError:
            logger.warning("Stripe is unreachable or rate limiting", exc_info=True)
            raise PaymentError(
                503, "The payment provider is temporarily unavailable, try again"
            ) from None
        except stripe.InvalidRequestError as error:
            logger.error("Stripe refused the checkout session: %s", error.user_message)
            raise PaymentError(
                502, "The payment provider refused this checkout"
            ) from None
        except stripe.StripeError:
            logger.exception("Stripe error while creating a checkout session")
            raise PaymentError(502, "The payment provider returned an error") from None
        if not session.url:
            raise PaymentError(502, "The payment provider returned no checkout page")
        return CheckoutSession(id=session.id, url=session.url)

    def construct_event(self, payload: bytes, signature: str | None) -> WebhookEvent:
        """Verify the signature of the raw body with Stripe's own code, then parse it."""
        secret = settings.STRIPE_WEBHOOK_SECRET
        if not secret:
            raise PaymentError(503, "Payments are not configured")
        try:
            stripe.Webhook.construct_event(
                payload, signature, secret, tolerance=WEBHOOK_TOLERANCE_SECONDS
            )
            raw = json.loads(payload)
        except (stripe.SignatureVerificationError, ValueError) as error:
            raise InvalidWebhookError(str(error)) from None
        data = raw.get("data") if isinstance(raw, dict) else None
        obj = data.get("object") if isinstance(data, dict) else None
        if (
            not isinstance(raw.get("id"), str)
            or not isinstance(raw.get("type"), str)
            or not isinstance(obj, dict)
        ):
            raise InvalidWebhookError("Unexpected event shape")
        return WebhookEvent(id=raw["id"], type=raw["type"], object=obj)


def get_payments() -> PaymentsGateway:
    """FastAPI dependency; tests override it with a fake."""
    return StripeGateway()
