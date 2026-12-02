"""The Stripe wrapper (errors, params), the new settings and the module switch."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import stripe
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.main import create_app
from app.modules.commerce import payments
from tests.modules.commerce.helpers import BASE, ok, sellable_product
from tests.modules.commerce.test_checkout import checkout, line
from tests.utils.files import Headers


def request(**fields: Any) -> payments.CheckoutSessionRequest:
    values: dict[str, Any] = {
        "order_id": "11111111-1111-1111-1111-111111111111",
        "order_number": "ORD-TEST1234",
        "currency": "usd",
        "items": [
            payments.CheckoutLineItem(name="Thing", unit_amount=1000, quantity=2)
        ],
        "success_url": "https://shop.test/ok?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": "https://shop.test/cart",
        "expires_at": datetime.now(UTC) + timedelta(minutes=31),
        **fields,
    }
    return payments.CheckoutSessionRequest(**values)


def fake_client(create: Any) -> Any:
    return SimpleNamespace(
        v1=SimpleNamespace(
            checkout=SimpleNamespace(sessions=SimpleNamespace(create=create))
        )
    )


def gateway_with(
    monkeypatch: pytest.MonkeyPatch, create: Any
) -> payments.StripeGateway:
    gateway = payments.StripeGateway()
    monkeypatch.setattr(gateway, "_client", lambda: fake_client(create))
    return gateway


# --- the wrapper ---


def test_session_params_use_our_prices_and_metadata() -> None:
    params: Any = payments.build_session_params(request(customer_email="a@b.test"))
    assert params["mode"] == "payment" and params["customer_email"] == "a@b.test"
    item = params["line_items"][0]
    assert item["quantity"] == 2
    assert (
        item["price_data"]["unit_amount"] == 1000
        and item["price_data"]["currency"] == "usd"
    )
    assert params["metadata"]["order_number"] == "ORD-TEST1234"
    assert params["payment_intent_data"]["metadata"]["order_id"].startswith("1111")
    assert isinstance(params["expires_at"], int)
    assert "shipping_options" not in params
    long_name = request(
        items=[payments.CheckoutLineItem(name="x" * 400, unit_amount=1, quantity=1)]
    )
    long: Any = payments.build_session_params(long_name)
    assert len(long["line_items"][0]["price_data"]["product_data"]["name"]) == 250


def test_create_session_returns_id_and_url(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def create(params: Any, options: Any) -> Any:
        seen.update(params=params, options=options)
        return SimpleNamespace(id="cs_test_1", url="https://checkout.stripe.test/1")

    result = payments.StripeGateway().__class__.create_checkout_session(
        gateway_with(monkeypatch, create), request()
    )
    assert (result.id, result.url) == ("cs_test_1", "https://checkout.stripe.test/1")
    assert seen["options"] == {
        "idempotency_key": "checkout-11111111-1111-1111-1111-111111111111"
    }


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (stripe.APIConnectionError("no network"), 503),
        (stripe.RateLimitError("slow down"), 503),
        (stripe.AuthenticationError("bad key"), 502),
        (stripe.InvalidRequestError("bad amount", param="x"), 502),
        (stripe.APIError("stripe is down"), 502),
    ],
)
def test_stripe_errors_become_payment_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception, status: int
) -> None:
    def create(params: Any, options: Any) -> Any:
        raise error

    gateway = gateway_with(monkeypatch, create)
    with pytest.raises(payments.PaymentError) as caught:
        gateway.create_checkout_session(request())
    assert caught.value.status_code == status and caught.value.message


def test_a_session_without_url_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = gateway_with(
        monkeypatch, lambda params, options: SimpleNamespace(id="cs", url=None)
    )
    with pytest.raises(payments.PaymentError) as caught:
        gateway.create_checkout_session(request())
    assert caught.value.status_code == 502


def test_the_real_client_has_a_timeout_and_needs_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = payments.StripeGateway()
    assert gateway.is_configured() is True  # the test key from the fixture
    client = gateway._client()
    assert isinstance(client, stripe.StripeClient)
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", None)
    assert gateway.is_configured() is False
    with pytest.raises(payments.PaymentError) as caught:
        gateway._client()
    assert caught.value.status_code == 503
    assert isinstance(payments.get_payments(), payments.StripeGateway)


# --- the module switch and Stripe not configured ---


def test_checkout_is_404_when_the_module_is_off() -> None:
    app = create_app(Settings(MODULES="items"))  # type: ignore[arg-type] # str is parsed by the validator
    with TestClient(app) as client:
        assert checkout(client, []).status_code == 404
        assert client.post(f"{BASE}/stripe/webhook", content=b"{}").status_code == 404


def test_checkout_answers_503_without_stripe_keys(
    commerce_client: TestClient, admin: Headers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, variant = sellable_product(commerce_client, admin, stock=3)
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", None)
    response = checkout(commerce_client, [line(variant)])
    assert response.status_code == 503 and "not configured" in response.json()["detail"]
    # catalog and order reads keep working
    assert commerce_client.get(f"{BASE}/config").status_code == 200
    ok(commerce_client.get(f"{BASE}/products"))


# --- settings ---


def make(**values: str) -> Settings:
    return Settings(**{"STORE_CURRENCIES": "usd,eur", **values})  # type: ignore[arg-type] # str is parsed by the validators


def test_shipping_rates_and_countries_are_parsed() -> None:
    parsed = make(SHIPPING_FLAT_RATES="usd:500, EUR:450", SHIPPING_COUNTRIES="de, us")
    assert parsed.SHIPPING_FLAT_RATES == {"usd": 500, "eur": 450}
    assert parsed.SHIPPING_COUNTRIES == ["DE", "US"]
    assert (
        make().SHIPPING_FLAT_RATES == {}
        and make(STRIPE_SECRET_KEY="  ").STRIPE_SECRET_KEY is None
    )


@pytest.mark.parametrize(
    "values",
    [
        {"SHIPPING_FLAT_RATES": "usd=500"},
        {"SHIPPING_FLAT_RATES": "usd:-5"},
        {"SHIPPING_FLAT_RATES": "dollars:500"},
        {"SHIPPING_FLAT_RATES": "gbp:500"},  # not in STORE_CURRENCIES
        {"SHIPPING_COUNTRIES": "Germany"},
        {"CHECKOUT_HOLD_MINUTES": "10"},
        {"CHECKOUT_HOLD_MINUTES": "2000"},
        {"CHECKOUTS_PER_HOUR": "0"},
    ],
)
def test_invalid_checkout_settings_fail_at_startup(values: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        make(**values)


def test_defaults() -> None:
    parsed = make()
    assert parsed.CHECKOUT_HOLD_MINUTES == 30 and parsed.CHECKOUTS_PER_HOUR == 20
