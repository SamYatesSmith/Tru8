"""Stripe webhooks end to end: a locally signed request through the real route (P0.3).

Guards B9 (stripe 10.8 -> 17.1: ``stripe.error`` disappears, ``StripeObject``
stops being a dict, the API version moves the subscription period onto items).

Each request is POSTed to ``/api/v1/payments/webhook`` on ``main.app`` with a
``Stripe-Signature`` header computed here (``t=<ts>,v1=HMAC-SHA256(secret,
"<ts>.<payload>")``) under a test ``whsec_`` secret, so ``construct_event`` and
``stripe.error.SignatureVerificationError`` run for real. Every SDK ``retrieve``
the handlers make is stubbed to return ``StripeObject.construct_from(...)`` —
the type the SDK really returns, so dict-style access on it is exercised.

Webhook payloads use the endpoint's API version (2025-09-30.clover): no
``invoice.subscription`` (it sits under ``parent.subscription_details``) and no
subscription-level period (it sits on ``items.data[0]``). The SDK's own reads
are pinned to 2024-06-20 on 10.8, so the stubbed ``Subscription.retrieve``
returns the legacy shape — except in the one test that pins what happens when
it does not.

Real ORM session (aiosqlite), the pattern of test_stripe_clover_webhooks.py.
No network: Redis dedupe is off, analytics and the founder email are stubbed,
and any off-host resolve/connect fails the test.
"""

import hashlib
import hmac
import json
import socket
import time
from datetime import datetime, timezone

import pytest
import stripe
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

import main
from app.api.v1 import payments
from app.core.config import settings
from app.core.database import get_session
from app.core.rate_limit import limiter
from app.models.payment_dispute import PaymentDispute
from app.models.user import Subscription, User
from app.services import payment_hold

SECRET = "whsec_p0_test_secret"
PRICE = "price_console_p0"
WEBHOOK = "/api/v1/payments/webhook"


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):  # test-only DDL shim
    return "JSON"


def _ts(y, m, d) -> int:
    # UTC, as the handlers read it (fromtimestamp(..., tz=timezone.utc)); a
    # naive datetime here made the date asserts fail on machines east of UTC.
    return int(datetime(y, m, d, tzinfo=timezone.utc).timestamp())


def _so(values: dict):
    """What the SDK returns: a StripeObject, not a dict."""
    return stripe.StripeObject.construct_from(values, "sk_test_p0")


def _legacy_subscription(
    sub_id, status="active", start=(2026, 11, 1), end=(2026, 12, 1)
):
    """Subscription.retrieve on stripe 10.8 (requests pinned to 2024-06-20)."""
    return _so(
        {
            "id": sub_id,
            "object": "subscription",
            "status": status,
            "customer": "cus_1",
            "current_period_start": _ts(*start),
            "current_period_end": _ts(*end),
            "items": {
                "object": "list",
                "data": [
                    {
                        "id": "si_1",
                        "price": {"id": PRICE, "recurring": {"interval": "month"}},
                    }
                ],
            },
        }
    )


# --- fixtures -----------------------------------------------------------------


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        for model in (User, Subscription, PaymentDispute):
            await conn.run_sync(lambda c, m=model: m.__table__.create(c))
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        s.add(User(id="user_a", email="a@example.com", credits=10))
        s.add(User(id="user_new", email="new@example.com"))
        s.add(
            Subscription(
                id="row1",
                user_id="user_a",
                plan="console",
                status="active",
                credits_per_month=200,
                credits_remaining=10,
                current_period_start=datetime(2026, 10, 1),
                current_period_end=datetime(2026, 11, 1),
                stripe_subscription_id="sub_1",
                stripe_customer_id="cus_1",
            )
        )
        await s.commit()
        yield s
    await engine.dispose()


@pytest.fixture
def no_network(monkeypatch):
    attempts = []
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    local = {"127.0.0.1", "::1", "localhost", None}

    def getaddrinfo(host, *a, **k):
        if host in local:
            return real_getaddrinfo(host, *a, **k)
        attempts.append(host)
        raise OSError("network blocked by test")

    def connect(sock, address):
        host = address[0] if isinstance(address, tuple) else address
        if host in local:
            return real_connect(sock, address)
        attempts.append(address)
        raise OSError("network blocked by test")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    yield attempts
    assert attempts == [], f"webhook test reached for the network: {attempts}"


@pytest.fixture
def app_env(session, no_network, monkeypatch):
    """main.app wired to the sqlite session, a known secret and price, no I/O."""
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", SECRET)
    # The route reads the module constant captured at import, not settings.
    monkeypatch.setattr(payments, "STRIPE_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(settings, "STRIPE_PRICE_ID_CONSOLE", PRICE)

    async def _no_redis():
        return None

    monkeypatch.setattr("app.core.redis.get_redis", _no_redis)

    events = []
    monkeypatch.setattr(
        payments, "schedule_event", lambda *a, **k: events.append((a, k))
    )
    monkeypatch.setattr(payment_hold, "_notify_founder", lambda *a: None)

    async def _session():
        yield session

    main.app.dependency_overrides[get_session] = _session
    limiter.reset()
    yield events
    limiter.reset()
    main.app.dependency_overrides.pop(get_session, None)


@pytest.fixture
def sdk(monkeypatch):
    """Record every SDK read; return StripeObjects."""
    calls = []
    subs = {}

    def sub_retrieve(sub_id, **kw):
        calls.append(("Subscription.retrieve", sub_id))
        return subs.get(sub_id) or _legacy_subscription(sub_id)

    monkeypatch.setattr(stripe.Subscription, "retrieve", sub_retrieve)
    return calls, subs


def _signed(event: dict, secret: str = SECRET):
    payload = json.dumps(event).encode()
    t = int(time.time())
    sig = hmac.new(
        secret.encode(), f"{t}.".encode() + payload, hashlib.sha256
    ).hexdigest()
    return payload, {
        "Stripe-Signature": f"t={t},v1={sig}",
        "Content-Type": "application/json",
    }


def _event(event_type: str, obj: dict, evt_id: str = "evt_p0") -> dict:
    return {
        "id": evt_id,
        "object": "event",
        "api_version": "2025-09-30.clover",
        "type": event_type,
        "data": {"object": obj},
    }


async def _post(event: dict, secret: str = SECRET):
    payload, headers = _signed(event, secret)
    async with AsyncClient(
        transport=ASGITransport(app=main.app), base_url="http://test"
    ) as client:
        return await client.post(WEBHOOK, content=payload, headers=headers)


# --- signature ------------------------------------------------------------------


async def test_bad_signature_is_rejected_400(app_env, sdk, session):
    """B9: construct_event + stripe.error.SignatureVerificationError -> 400,
    and no handler runs."""
    resp = await _post(
        _event("invoice.paid", {"id": "in_x", "subscription": "sub_1"}),
        secret="whsec_wrong",
    )
    assert resp.status_code == 400
    assert "Invalid signature" in resp.text
    assert sdk[0] == []
    assert (await session.get(Subscription, "row1")).credits_remaining == 10


# --- checkout.session.completed -------------------------------------------------


async def test_checkout_completed_creates_subscription(app_env, sdk, session):
    """B9: the checkout path reads Subscription.retrieve (a StripeObject) with
    .get() and item indexing, and creates the Console subscription row."""
    resp = await _post(
        _event(
            "checkout.session.completed",
            {
                "id": "cs_1",
                "object": "checkout.session",
                "client_reference_id": "user_new",
                "subscription": "sub_new",
                "metadata": {"user_id": "user_new", "plan": "console"},
            },
        )
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "success"}
    assert sdk[0] == [("Subscription.retrieve", "sub_new")]

    from sqlalchemy import select

    row = (
        await session.execute(
            select(Subscription).where(Subscription.user_id == "user_new")
        )
    ).scalar_one()
    assert row.plan == "console"
    assert row.status == "active"
    assert row.credits_per_month == 200
    assert row.credits_remaining == 200
    assert row.billing_interval == "month"
    assert row.stripe_subscription_id == "sub_new"
    assert row.stripe_customer_id == "cus_1"
    assert row.current_period_start.date() == datetime(2026, 11, 1).date()
    assert row.current_period_end.date() == datetime(2026, 12, 1).date()
    assert (await session.get(User, "user_new")).credits == 200
    assert [a[0] for a, _ in app_env] == ["subscription_started"]


async def test_checkout_completed_agent_credit_pack(app_env, sdk, session):
    """B9: a credit-pack checkout (metadata read off a StripeObject) adds pence."""
    resp = await _post(
        _event(
            "checkout.session.completed",
            {
                "id": "cs_pack",
                "object": "checkout.session",
                "client_reference_id": "user_a",
                "amount_total": 300,
                "metadata": {
                    "purchase_type": "agent_credits",
                    "pence_value": "300",
                    "credit_pack": "20",
                },
            },
        )
    )
    assert resp.status_code == 200, resp.text
    assert sdk[0] == []
    user = await session.get(User, "user_a")
    await session.refresh(user)
    assert user.credit_balance_pence == 300


# --- customer.subscription.updated ----------------------------------------------

CLOVER_SUBSCRIPTION = {
    "id": "sub_1",
    "object": "subscription",
    "status": "past_due",
    "customer": "cus_1",
    # clover: no top-level current_period_*; the period lives on the item
    "items": {
        "object": "list",
        "data": [
            {
                "id": "si_1",
                "current_period_start": _ts(2026, 11, 1),
                "current_period_end": _ts(2026, 12, 1),
                "price": {"id": PRICE, "recurring": {"interval": "month"}},
            }
        ],
    },
}


async def test_subscription_updated_clover_payload(app_env, sdk, session):
    """B9: a clover-shaped update lands; the period comes from the SDK read."""
    calls, subs = sdk
    subs["sub_1"] = _legacy_subscription("sub_1", status="past_due")

    resp = await _post(_event("customer.subscription.updated", CLOVER_SUBSCRIPTION))

    assert resp.status_code == 200, resp.text
    assert calls == [("Subscription.retrieve", "sub_1")]
    row = await session.get(Subscription, "row1")
    assert row.status == "past_due"
    assert row.current_period_start.date() == datetime(2026, 11, 1).date()
    assert row.current_period_end.date() == datetime(2026, 12, 1).date()
    assert row.credits_remaining == 10  # not active: no allowance reset


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "Today the handler reads current_period_* at the TOP level of the SDK "
        "read, which only the 2024-06-20 API version returns. When B9 pins a "
        "newer API version, Subscription.retrieve returns the clover shape and "
        "this is a 500 until B9 step 1 reads items.data[0] — at which point this "
        "XPASSes and the marker must go."
    ),
)
async def test_subscription_updated_when_sdk_read_is_clover_shaped(
    app_env, sdk, session
):
    """B9: pins the gap B9 step 1 closes (currently a 500)."""
    calls, subs = sdk
    subs["sub_1"] = _so(CLOVER_SUBSCRIPTION)

    resp = await _post(_event("customer.subscription.updated", CLOVER_SUBSCRIPTION))

    assert resp.status_code == 200, resp.text


# --- invoice.paid / invoice.payment_failed ----------------------------------------

INVOICE_SHAPES = {
    "legacy": {"id": "in_1", "object": "invoice", "subscription": "sub_1"},
    "clover": {
        "id": "in_1",
        "object": "invoice",
        "parent": {
            "type": "subscription_details",
            "subscription_details": {"subscription": "sub_1"},
        },
    },
}


@pytest.mark.parametrize("shape", sorted(INVOICE_SHAPES))
async def test_invoice_paid_rolls_period_and_resets_allowance(
    app_env, sdk, session, shape
):
    """B9: a renewal in either invoice shape rolls the period forward and
    resets the monthly allowance."""
    resp = await _post(_event("invoice.paid", INVOICE_SHAPES[shape]))

    assert resp.status_code == 200, resp.text
    assert sdk[0] == [("Subscription.retrieve", "sub_1")]
    row = await session.get(Subscription, "row1")
    assert row.current_period_start.date() == datetime(2026, 11, 1).date()
    assert row.current_period_end.date() == datetime(2026, 12, 1).date()
    assert row.status == "active"
    assert row.credits_remaining == 200
    assert (await session.get(User, "user_a")).credits == 200


@pytest.mark.parametrize("shape", sorted(INVOICE_SHAPES))
async def test_invoice_payment_failed_marks_past_due(app_env, sdk, session, shape):
    """B9: a failed renewal in either shape marks the subscription past_due."""
    resp = await _post(_event("invoice.payment_failed", INVOICE_SHAPES[shape]))

    assert resp.status_code == 200, resp.text
    assert sdk[0] == []
    assert (await session.get(Subscription, "row1")).status == "past_due"


async def test_stripe_outage_on_renewal_is_500_so_stripe_retries(
    app_env, session, monkeypatch
):
    """B9: stripe.error.StripeError from the SDK -> 500 (Stripe retries)."""

    def down(sub_id, **kw):
        raise stripe.error.APIConnectionError("stripe unreachable")

    monkeypatch.setattr(stripe.Subscription, "retrieve", down)
    resp = await _post(_event("invoice.paid", INVOICE_SHAPES["clover"]))

    assert resp.status_code == 500
    assert (await session.get(Subscription, "row1")).credits_remaining == 10


# --- charge.dispute.created (payment_hold reads) ---------------------------------


async def test_dispute_created_places_hold_and_revokes(app_env, session, monkeypatch):
    """B9: the dispute path reads Dispute, Charge, checkout Session list and
    Invoice through the SDK (payment_hold.py + payments.py), all StripeObjects."""
    calls = []

    def dispute_retrieve(i, **kw):
        calls.append(("Dispute.retrieve", i))
        return _so(
            {
                "id": i,
                "object": "dispute",
                "status": "needs_response",
                "charge": "ch_1",
                "amount": 2000,
                "currency": "gbp",
                "reason": "fraudulent",
            }
        )

    def charge_retrieve(i, **kw):
        calls.append(("Charge.retrieve", i))
        return _so(
            {
                "id": i,
                "object": "charge",
                "customer": "cus_1",
                "payment_intent": "pi_1",
                "invoice": None,
            }
        )

    def session_list(**kw):
        calls.append(("checkout.Session.list", kw.get("payment_intent")))
        return _so(
            {
                "object": "list",
                "data": [{"id": "cs_1", "client_reference_id": "user_a"}],
            }
        )

    monkeypatch.setattr(stripe.Dispute, "retrieve", dispute_retrieve)
    monkeypatch.setattr(stripe.Charge, "retrieve", charge_retrieve)
    monkeypatch.setattr(stripe.checkout.Session, "list", session_list)

    resp = await _post(
        _event(
            "charge.dispute.created",
            {"id": "dp_1", "object": "dispute", "charge": "ch_1"},
        )
    )

    assert resp.status_code == 200, resp.text
    assert calls == [
        ("Dispute.retrieve", "dp_1"),
        ("Charge.retrieve", "ch_1"),
        ("checkout.Session.list", "pi_1"),
        ("Charge.retrieve", "ch_1"),
    ]
    dispute = await session.get(PaymentDispute, "dp_1")
    assert (dispute.user_id, dispute.status, dispute.amount) == (
        "user_a",
        "needs_response",
        2000,
    )
    assert (await session.get(Subscription, "row1")).credits_remaining == 0
    assert (await session.get(User, "user_a")).credits == 0


# --- charge.refunded (Charge + Invoice reads, then cancel) ---------------------


def _refund_sdk(monkeypatch, invoice: dict):
    """Stub the refund path's SDK reads; return the list of cancelled ids."""
    cancelled = []
    monkeypatch.setattr(
        stripe.Charge,
        "retrieve",
        lambda i, **kw: _so({"id": i, "object": "charge", "invoice": "in_1"}),
    )
    monkeypatch.setattr(
        stripe.Invoice, "retrieve", lambda i, **kw: _so({"id": i, **invoice})
    )
    monkeypatch.setattr(
        stripe.Subscription, "cancel", lambda i, **kw: cancelled.append(i)
    )
    return cancelled


_REFUND_EVENT = {
    "id": "ch_1",
    "object": "charge",
    "customer": "cus_1",
    "refunded": True,
}


async def test_full_refund_revokes_and_cancels_subscription(
    app_env, sdk, session, monkeypatch
):
    """B9: a full refund of a subscription payment revokes the allowance and
    cancels the subscription. Invoice.retrieve returns the legacy shape the SDK
    gets today (requests pinned to 2024-06-20): a top-level ``subscription``."""
    cancelled = _refund_sdk(monkeypatch, {"object": "invoice", "subscription": "sub_1"})

    resp = await _post(_event("charge.refunded", _REFUND_EVENT))

    assert resp.status_code == 200, resp.text
    assert cancelled == ["sub_1"]
    assert (await session.get(Subscription, "row1")).credits_remaining == 0
    assert (await session.get(User, "user_a")).credits == 0


@pytest.mark.xfail(
    strict=True,
    reason=(
        "B9 trap (issues log #24): payments.py reads Invoice.retrieve(...)"
        ".get('subscription'), which the clover API version moved under "
        "parent.subscription_details. Once the SDK reads at that version a "
        "refund silently stops cancelling. Flips to a pass when B9 step 1 reads "
        "both shapes; remove this marker then."
    ),
)
async def test_full_refund_cancels_when_sdk_invoice_is_clover_shaped(
    app_env, sdk, session, monkeypatch
):
    cancelled = _refund_sdk(
        monkeypatch,
        {
            "object": "invoice",
            "parent": {"subscription_details": {"subscription": "sub_1"}},
        },
    )

    resp = await _post(_event("charge.refunded", _REFUND_EVENT))

    assert resp.status_code == 200, resp.text
    assert cancelled == ["sub_1"]
