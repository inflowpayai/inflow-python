import asyncio
import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, ErrorData
from mpp import Challenge
from mpp.client.spend import AssetLimit, Context, Plan
from mpp.errors import PaymentLimitExceededError
from mpp.extensions.mcp.constants import META_CREDENTIAL
from mpp.extensions.mcp.types import MCPChallenge

from inflowpay import ClientOptions
from inflowpay.mpp import WireObject, to_pympp_challenge
from inflowpay.mpp.buyer import (
    BuyerMethod,
    ChallengePolicy,
    MppPaymentDeclinedError,
    MppPaymentFailedError,
    payment_transport,
)
from inflowpay.mpp.mcp import call_tool
from mpp_support import create_credential
from test_card_buyer import MERCHANT
from test_card_buyer import ready as card_ready
from test_card_seller import PAYLOAD
from test_mpp_buyer import ID, PENDING, ready, subscription
from test_mpp_controls import TOKEN, wire


class Seller:
    def __init__(self, *offers: Challenge):
        self.offers = offers
        self.calls = 0

    def http(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if not self.offers or "authorization" in request.headers:
            return httpx.Response(200)
        return httpx.Response(
            402, headers=[("www-authenticate", c.to_www_authenticate(c.realm)) for c in self.offers]
        )

    async def call_tool(
        self,
        name: str,
        arguments: WireObject | None = None,
        *,
        meta: WireObject | None = None,
        read_timeout_seconds: timedelta | None = None,
    ) -> CallToolResult:
        self.calls += 1
        if not self.offers or (meta and META_CREDENTIAL in meta):
            return CallToolResult(content=[])
        raise McpError(
            ErrorData(
                code=-32042,
                message="Payment required",
                data={
                    "challenges": [
                        MCPChallenge.from_core(c, c.realm, expires=c.expires).to_dict()
                        for c in self.offers
                    ]
                },
            )
        )

    async def pay(
        self,
        transport: str,
        methods: list[BuyerMethod],
        policy: ChallengePolicy | None = None,
        **options: Any,
    ) -> None:
        if transport == "mcp":
            await call_tool(self, "report", methods=methods, on_challenge=policy)
        else:
            async with httpx.AsyncClient(
                transport=payment_transport(
                    methods, inner=httpx.MockTransport(self.http), on_challenge=policy, **options
                )
            ) as client:
                assert (await client.get("https://seller.example")).status_code == 200


@pytest.mark.parametrize("transport", ["http", "mcp"])
@pytest.mark.parametrize("kind", ["charge", "purchase", "access"])
@pytest.mark.parametrize("outcome", ["allow", "decline", "failure", "platform refusal", "invalid"])
async def test_automatic_policy(transport: str, kind: str, outcome: str) -> None:
    selected = (
        to_pympp_challenge(wire("inflow", "4", currency="USDT"))
        if kind == "charge"
        else subscription()
    )
    offers = [selected]
    if kind == "charge":
        offers.insert(0, to_pympp_challenge({**wire("inflow", "6", currency="USDC"), "id": "over"}))
    card = to_pympp_challenge(wire("card", "400"))
    seller = Seller(*offers, card)
    paths: list[str] = []
    seen: list[Challenge] = []
    started = asyncio.Event()
    release = asyncio.Event()

    def platform(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if outcome == "platform refusal":
            return httpx.Response(200, json={"state": "failed", "problem": {"detail": "Denied"}})
        if request.method == "POST" and kind != "access":
            return httpx.Response(200, json=PENDING)
        return httpx.Response(
            200,
            json=ready(
                json.loads(request.content)["challenge"]
                if kind == "access"
                else {
                    "id": selected.id,
                    "method": "inflow",
                    "realm": selected.realm,
                    "intent": selected.intent,
                    "request": selected.request_b64,
                }
            ),
        )

    async def policy(c: Challenge) -> Any:
        seen.append(c)
        started.set()
        await release.wait()
        if outcome == "failure":
            raise LookupError("policy unavailable")
        if outcome == "invalid":
            return "yes"
        return outcome != "decline"

    opts = ClientOptions(transport=httpx.MockTransport(platform))
    async with (
        BuyerMethod(
            opts,
            intent=selected.intent,
            subscription_id=ID if kind == "access" else None,
            max_amount="5" if kind == "charge" else None,
            currencies=["USDC", "USDT"] if kind == "charge" else None,
        ) as buyer,
        BuyerMethod(opts, method="card", merchant=MERCHANT, max_amount="5") as fallback,
    ):
        assert fallback.can_handle_challenge and fallback.can_handle_challenge(card)
        task = asyncio.create_task(seller.pay(transport, [buyer, fallback], policy))
        await asyncio.wait_for(started.wait(), 2)
        assert not paths
        release.set()
        if outcome == "allow":
            await task
            assert seller.calls == 2
            assert paths == (
                [f"/v1/subscriptions/{ID}/authorize"]
                if kind == "access"
                else ["/v1/transactions/mpp", "/v1/transactions/transaction/mpp"]
            )
        else:
            with pytest.raises(
                {
                    "decline": MppPaymentDeclinedError,
                    "failure": LookupError,
                    "platform refusal": MppPaymentFailedError,
                    "invalid": TypeError,
                }[outcome]
            ):
                await task
            assert seller.calls == 1
            assert len(paths) == int(outcome == "platform refusal")
        assert len(seen) == 1 and seen[0].request == selected.request


@pytest.mark.parametrize(
    "name,asset,amount", [("card", "usd", 125), ("tempo", TOKEN, 5000000), ("inflow", "USD", 1)]
)
async def test_native_spending(name: str, asset: str, amount: int) -> None:
    calls = []
    authorized = []

    def platform(request: httpx.Request) -> httpx.Response:
        challenge = json.loads(request.content)["challenge"]
        calls.append(challenge)
        result = (
            card_ready({"challenge": challenge, "payload": PAYLOAD})
            if name == "card"
            else ready(challenge)
        )
        return httpx.Response(200, json=result)

    def authorize(plan: Plan, context: Context) -> None:
        authorized.append(plan.requirement.amount)

    limit = [AssetLimit(network=name, asset=asset, amount=amount)]
    async with BuyerMethod(
        ClientOptions(transport=httpx.MockTransport(platform)),
        method=name,
        merchant=MERCHANT if name == "card" else None,
    ) as buyer:
        for price in [str(amount + 1), "1.01"]:
            if price == "1.01" and name != "inflow":
                continue
            with pytest.raises(PaymentLimitExceededError):
                await Seller(to_pympp_challenge(wire(name, price))).pay(
                    "http", [buyer], max_payment=limit, authorize=authorize
                )
        assert not calls and not authorized
        exact = to_pympp_challenge(wire(name, str(amount)))
        await Seller(exact).pay("http", [buyer], max_payment=limit, authorize=authorize)
        assert authorized == [amount] and len(calls) == 1


async def test_reusable_policy_and_direct_limits() -> None:
    selected = to_pympp_challenge(wire("inflow", "1.01"))
    excessive = to_pympp_challenge(wire("inflow", "1.02"))
    terms: list[dict[str, Any]] = []
    instruments: list[str] = []

    def policy(c: Challenge) -> bool:
        terms.append(c.request.copy())
        c.request["amount"] = "0"
        return True

    def platform(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        instruments.append(body["options"]["instrumentId"])
        assert body["challenge"]["request"] == selected.request_b64
        return httpx.Response(200, json=ready(body["challenge"]))

    for identifier in [ID, "22222222-2222-4222-8222-222222222222"]:
        async with BuyerMethod(
            ClientOptions(transport=httpx.MockTransport(platform)),
            instrument_id=identifier,
            currencies=["USD"],
            max_amount="1.01",
        ) as method:
            for transport in ["http", "mcp"]:
                await Seller().pay(transport, [method], policy)
                await Seller(excessive, selected).pay(transport, [method], policy)
            await create_credential(method, selected)
            with pytest.raises(ValueError):
                await create_credential(method, excessive)
            assert instruments[-3:] == [identifier] * 3
    assert terms == [selected.request] * 4 and len(instruments) == 6


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("control", ["authorize", "max_payment"])
async def test_subscription_spending(existing: bool, control: str) -> None:
    def unexpected(*args: Any) -> Any:
        pytest.fail("subscription reached authorization or platform")

    async with BuyerMethod(
        ClientOptions(transport=httpx.MockTransport(unexpected)),
        intent="subscription",
        subscription_id=ID if existing else None,
    ) as method:
        with pytest.raises(PaymentLimitExceededError) as error:
            await Seller(subscription()).pay(
                "http",
                [method],
                lambda c: True,
                **{
                    control: unexpected
                    if control == "authorize"
                    else [AssetLimit(network="inflow", asset="USD", amount=1)]
                },
            )
        assert error.value.reason == "intent"


@pytest.mark.parametrize("error", [PermissionError("refused"), RuntimeError("unavailable")])
async def test_native_policy_failure_stops_payment(error: Exception) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("platform request after refusal")

    amounts = []

    async def authorize(plan: Plan, context: Context) -> None:
        amounts.append(plan.requirement.amount)
        raise error

    async with BuyerMethod(
        ClientOptions(transport=httpx.MockTransport(unexpected)), currencies=["USD"], max_amount="5"
    ) as method:
        seller = Seller(
            *(
                to_pympp_challenge({**wire("inflow", price), "id": price})
                for price in ["6", "5", "4"]
            )
        )
        with pytest.raises(type(error)) as raised:
            await seller.pay("http", [method], authorize=authorize)
        assert raised.value is error
        assert amounts == [5] and seller.calls == 1


async def test_challenge_expires_while_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime
    from unittest.mock import Mock

    from mpp.errors import PaymentExpiredError

    expiry = datetime.now(UTC) + timedelta(days=1)
    challenge = to_pympp_challenge({**wire("inflow", "1"), "expires": expiry.isoformat()})
    reviewed = []

    async def wait(c: Challenge) -> bool:
        reviewed.append(c.id)
        # Advance only the Buyer's clock after pympp has selected a valid challenge.
        clock = Mock(wraps=datetime)
        clock.now.return_value = expiry
        monkeypatch.setattr("inflowpay.mpp.buyer.datetime", clock)
        return True

    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("expired challenge reached platform")

    async with BuyerMethod(ClientOptions(transport=httpx.MockTransport(unexpected))) as method:
        with pytest.raises(PaymentExpiredError):
            await Seller(challenge).pay("http", [method], wait)
    assert reviewed == [challenge.id]
