from collections.abc import Generator
from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, settings
from app.core.roles import UserRole
from app.core.storage import get_storage
from app.main import create_app
from app.modules.commerce import events, payments
from tests.modules.commerce.fake_payments import FakePayments, configure_stripe
from tests.utils.files import Headers, MakeUser
from tests.utils.storage import FakeStorage


@pytest.fixture(scope="module")
def storage() -> FakeStorage:
    return FakeStorage()


@pytest.fixture(scope="module")
def commerce_client(storage: FakeStorage) -> Generator[TestClient]:
    """A client for an app with the commerce module enabled (and a fake bucket)."""
    overrides: dict[str, str] = {"MODULES": "items,commerce"}
    app = create_app(Settings(**overrides))  # type: ignore[arg-type] # str is parsed by the validator
    app.dependency_overrides[get_storage] = lambda: storage
    with TestClient(app) as client:
        yield client


@pytest.fixture(autouse=True)
def store_currencies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Three currencies, including the zero-decimal yen."""
    monkeypatch.setattr(settings, "STORE_CURRENCIES", ["usd", "eur", "jpy"])
    monkeypatch.setattr(settings, "STORE_DEFAULT_CURRENCY", "usd")
    monkeypatch.setattr(settings, "STORE_TIMEZONE", "Europe/Berlin")


@pytest.fixture
def admin(make_user: MakeUser) -> Headers:
    return make_user(UserRole.admin)[1]


@pytest.fixture(autouse=True)
def checkout_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stripe test keys (never real ones), flat shipping, and a rate limit tests do not hit."""
    configure_stripe(monkeypatch)
    monkeypatch.setattr(settings, "SHIPPING_FLAT_RATES", {"usd": 500, "eur": 450})
    monkeypatch.setattr(settings, "CHECKOUTS_PER_HOUR", 10_000)
    monkeypatch.setattr(settings, "CHECKOUT_HOLD_MINUTES", 30)


@pytest.fixture
def gateway(commerce_client: TestClient) -> Generator[FakePayments]:
    """The fake gateway installed in the commerce app for one test."""
    fake = FakePayments()
    commerce_client.app.dependency_overrides[payments.get_payments] = lambda: fake  # type: ignore[attr-defined] # FastAPI app
    yield fake
    commerce_client.app.dependency_overrides.pop(payments.get_payments, None)  # type: ignore[attr-defined] # FastAPI app


@dataclass
class Hooks:
    paid: list[events.OrderPaid] = field(default_factory=list)
    refunded: list[events.OrderRefunded] = field(default_factory=list)


@pytest.fixture
def hooks() -> Generator[Hooks]:
    """Collects the `order_paid` / `order_refunded` events of the test."""
    events.clear_handlers()
    seen = Hooks()
    events.on_order_paid(seen.paid.append)
    events.on_order_refunded(seen.refunded.append)
    yield seen
    events.clear_handlers()
