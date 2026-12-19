import base64
import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from solders.pubkey import Pubkey
from x402 import x402ResourceServer
from x402.http.middleware.fastapi import payment_middleware
from x402.schemas import PaymentPayload, PaymentRequired, PaymentRequirements, SupportedKind

from inflowpay import ClientOptions
from inflowpay.x402.buyer import Buyer, X402PaymentError
from inflowpay.x402.facilitator import Facilitator
from inflowpay.x402.seller import Seller
from test_x402_buyer import RESOURCE, Platform
from test_x402_seller import Platform as SellerPlatform

NETWORK = "solana:EtWTRABZaYq6iMfeYKouRu166VU2xqa1"
MINT = "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU"
PRIMARY = str(Pubkey.new_unique())
SPLITS = [{"payTo": str(Pubkey.new_unique()), "amount": str(i)} for i in range(1, 10)]
KIND = {
    "network": NETWORK,
    "scheme": "exact",
    "x402Version": 2,
    "extra": {"maxSplits": 8, "transactionVersions": [0, 1]},
}


def seller_platform() -> SellerPlatform:
    platform = SellerPlatform()
    platform.config.update(
        wallets=[
            {"address": PRIMARY, "blockchain": "SOLANA", "feePayer": str(Pubkey.new_unique())}
        ],
        assets=[
            {
                "assetId": MINT,
                "assetName": "USDC",
                "currency": "USDC",
                "blockchain": "SOLANA",
                "network": NETWORK,
                "decimals": 6,
                "assetTransferMethod": "solana",
            }
        ],
        supported=[KIND],
    )
    platform.supported = {"kinds": [KIND]}
    return platform


async def test_split_route_to_managed_approval_and_tampered_acceptance() -> None:
    platform = seller_platform()
    async with (
        await Seller.create(platform.options()) as seller,
        await Facilitator.create(platform.options()) as facilitator,
    ):
        resource = x402ResourceServer(facilitator)
        for entry in await seller.scheme_registrations(schemes=["exact"]):
            resource.register(entry["network"], entry["server"])
        route = await seller.route("0.5 USDC", schemes=["exact"], networks=[NETWORK])
        assert isinstance(route.accepts, list)
        offer = route.accepts[0]
        offer.extra = {**(offer.extra or {}), "splits": SPLITS[:8]}
        app = FastAPI()
        app.middleware("http")(payment_middleware({"GET /paid": route}, resource))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="https://seller.test"
        ) as client:
            response = await client.get("/paid")
        assert response.status_code == 402
        challenge = PaymentRequired.model_validate_json(
            base64.b64decode(response.headers["payment-required"])
        )
        req = challenge.accepts[0]
        assert req.amount == "500000" and req.extra["splits"] == SPLITS[:8]
        assert "maxSplits" not in req.extra
        buyer_platform = Platform()
        buyer_platform.supported = {"kinds": [KIND]}
        async with await Buyer.create(
            ClientOptions(api_key="test", transport=buyer_platform)
        ) as buyer:
            selected = await buyer.select_inflow_requirement(challenge)
            assert selected == req
            await buyer.prepare(req, RESOURCE)
        submitted = json.loads(buyer_platform.requests[-1].content)
        assert submitted["accept"] == req.model_dump(by_alias=True, exclude_none=True)
        payload = PaymentPayload(
            accepted=req.model_copy(deep=True), payload={"transaction": "test"}
        )
        assert resource.find_matching_requirements([req], payload) == req
        payload.accepted.extra["splits"][0]["amount"] = "2"
        assert resource.find_matching_requirements([req], payload) is None


@pytest.mark.parametrize(
    ("kind", "terms", "total"),
    [
        ({"extra": {}}, SPLITS[:1], "100"),
        ({"extra": {"maxSplits": True}}, SPLITS[:1], "100"),
        ({"extra": {"maxSplits": 1}}, SPLITS[:2], "100"),
        ({"extra": {"maxSplits": 10}}, SPLITS, "100"),
        ({"x402Version": 1}, SPLITS[:1], "100"),
        ({"network": "solana:other"}, SPLITS[:1], "100"),
        ({"scheme": "upto"}, SPLITS[:1], "100"),
        ({}, None, "100"),
        ({}, [None], "100"),
        ({}, SPLITS[:1], "18446744073709551616"),
        ({}, SPLITS[:2], "3"),
        ({}, [SPLITS[0], SPLITS[0]], "100"),
        ({}, [{"payTo": PRIMARY, "amount": "1"}], "100"),
        ({}, [{"payTo": "0" * 32, "amount": "1"}], "100"),
        ({}, [{"payTo": "1" * 33, "amount": "1"}], "100"),
        ({}, [{"payTo": "bad", "amount": "1"}], "100"),
        ({}, [{**SPLITS[0], "ataCreationRequired": True}], "100"),
        ({}, [{**SPLITS[0], "memo": "é" * 284}], "100"),
        ({}, [{**SPLITS[0], "amount": "01"}], "100"),
        ({}, [{**SPLITS[0], "amount": 1}], "100"),
    ],
)
async def test_unsupported_split_never_advertised_or_submitted(
    kind: dict[str, Any], terms: object, total: str
) -> None:
    requirement = PaymentRequirements(
        scheme="exact",
        network=NETWORK,
        asset=MINT,
        amount=total,
        pay_to=PRIMARY,
        max_timeout_seconds=60,
        extra={"splits": terms},
    )
    advertised = {**KIND, **kind}
    platform = Platform()
    platform.supported = {"kinds": [advertised]}
    async with await Buyer.create(ClientOptions(api_key="test", transport=platform)) as buyer:
        with pytest.raises(X402PaymentError, match="cannot sign"):
            await buyer.prepare(requirement, RESOURCE)
    assert [r.method for r in platform.requests] == ["GET"]
    async with await Seller.create(seller_platform().options()) as seller:
        registration = (await seller.scheme_registrations(schemes=["exact"]))[0]
        with pytest.raises(ValueError, match="Unsupported Solana"):
            registration["server"].enhance_payment_requirements(
                requirement, SupportedKind.model_validate(advertised), []
            )
