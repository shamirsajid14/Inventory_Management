from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest, new as hmac_new
import json
from os import getenv
from typing import Protocol

from inventory_app.inventory.models import InventoryError


@dataclass(frozen=True)
class ProviderResult:
    status: str
    reference: str | None


@dataclass(frozen=True)
class CredentialField:
    name: str
    label: str
    required: bool = False


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    label: str
    methods: tuple[str, ...]
    modes: tuple[str, ...]
    fields: tuple[CredentialField, ...]
    live_verified: bool = False


class PaymentAdapter(Protocol):
    def test_connection(self) -> bool: ...
    def start(self, attempt) -> ProviderResult: ...
    def check(self, attempt) -> ProviderResult: ...
    def notification(self, body: bytes, headers) -> dict: ...
    def refund(self, attempt, amount, reference) -> ProviderResult: ...


class TestAdapter:
    def __init__(self, webhook_secret=None):
        self._webhook_secret = webhook_secret

    def test_connection(self):
        return True

    def start(self, attempt):
        return self.check(attempt)

    def check(self, attempt):
        scenario = attempt["scenario"]
        if scenario == "decline":
            status = "declined"
        elif scenario == "approve" or (scenario == "late" and attempt["elapsed"] >= 10):
            status = "confirmed"
        else:
            status = "timed_out"
        return ProviderResult(status, f"test-{attempt['id']}")

    def notification(self, body, headers):
        secret = self._webhook_secret
        if not secret:
            raise InventoryError("A test webhook secret must be configured for this connection.", status=503)
        signature = hmac_new(secret.encode(), body, sha256).hexdigest()
        supplied = headers.get("x-test-signature", "")
        if not supplied.isascii() or not compare_digest(supplied, signature):
            raise InventoryError("Invalid provider signature.", status=401)
        try:
            return json.loads(body)
        except (UnicodeDecodeError, ValueError):
            raise InventoryError("Invalid payment notification.", status=422) from None

    def refund(self, attempt, amount, reference):
        return ProviderResult("confirmed", f"test-refund-{reference}")


TEST_SPEC = ProviderSpec("test", "Test simulator", ("card", "wallet"), ("sandbox",), (
    CredentialField("webhook_secret", "Webhook signing secret"),
))
PROVIDERS = {TEST_SPEC.name: (TEST_SPEC, lambda credentials: TestAdapter(credentials.get("webhook_secret")))}


def provider_specs():
    return [spec for spec, _ in PROVIDERS.values()]


def provider_spec(provider):
    if provider not in PROVIDERS:
        raise InventoryError("Select a supported payment provider.")
    return PROVIDERS[provider][0]


def supports_mode(spec, mode):
    return mode in spec.modes and (mode != "live" or spec.live_verified)


def mode_enabled(mode):
    return (mode, getenv("PAYMENT_MODE", "test")) in {("sandbox", "test"), ("live", "live")}


def configured_adapter(provider, mode, credentials) -> PaymentAdapter:
    spec = provider_spec(provider)
    if not supports_mode(spec, mode):
        raise InventoryError("This provider does not support the selected mode.", status=409)
    return PROVIDERS[provider][1](credentials)


def adapter(provider) -> PaymentAdapter:
    if provider == "test" and mode_enabled("sandbox"):
        return TestAdapter(getenv("PAYMENT_TEST_WEBHOOK_SECRET"))
    raise InventoryError("This payment provider is unavailable in the configured mode.", status=503)
