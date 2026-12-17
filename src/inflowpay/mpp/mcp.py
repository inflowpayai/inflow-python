"""InFlow's payment policy for MCP tool calls."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol

import rfc8785
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult
from mpp.errors import PaymentOutcomeUnknownError
from mpp.extensions.mcp import McpClient, McpToolResult
from mpp.extensions.mcp.constants import CODE_PAYMENT_REQUIRED, META_CREDENTIAL
from mpp.extensions.mcp.types import MCPCredential
from mpp.runtime import ChallengeCandidate, ClientMethod, CredentialParams

from ._wire import WireObject, object_value
from .buyer import BuyerMethod, ChallengePolicy, _check_policy

__all__ = ["call_tool"]


class _Session(Protocol):
    async def call_tool(
        self,
        name: str,
        arguments: WireObject | None = None,
        *,
        read_timeout_seconds: timedelta | None = None,
        meta: WireObject | None = None,
    ) -> CallToolResult: ...


def _reviewed_method(method: BuyerMethod, policy: ChallengePolicy) -> ClientMethod:
    # MCP can skip ordered candidates during realm checks. Review only the selected one.
    async def create(params: CredentialParams) -> str:
        await _check_policy(policy, params.challenge)
        return await method.create_credential(params)

    return ClientMethod(
        method=method.method,
        create_credential=create,
        can_handle_challenge=method.can_handle_challenge,
        can_handle_request=method.can_handle_request,
        transaction_hash=method.transaction_hash,
        spending_fee=method.spending_fee,
    )


async def call_tool(
    session: _Session,
    name: str,
    arguments: WireObject | None = None,
    *,
    methods: Sequence[BuyerMethod],
    on_challenge: ChallengePolicy | None = None,
    timeout: float | None = None,
    meta: WireObject | None = None,
) -> McpToolResult:
    """Pay for a tool call without automatically authorizing a replacement challenge."""
    offered: Sequence[ChallengeCandidate] = ()
    paid_method: ClientMethod | None = None
    paid: MCPCredential | None = None
    allow_resend = False

    class PaidSession:
        async def call_tool(
            self,
            name: str,
            arguments: WireObject | None,
            *,
            meta: WireObject | None = None,
            read_timeout_seconds: float | None = None,
        ) -> CallToolResult:
            nonlocal paid, paid_method, allow_resend
            first_send = paid is None
            if first_send and meta is not None and META_CREDENTIAL in meta:
                paid = MCPCredential.from_dict(object_value(meta[META_CREDENTIAL]))
                original = paid.challenge.to_core()
                paid_method = next((c.method for c in offered if c.challenge == original), None)
            allow_resend = False
            limit = (
                timedelta(seconds=read_timeout_seconds)
                if read_timeout_seconds is not None
                else None
            )
            try:
                return await session.call_tool(
                    name, arguments, meta=meta, read_timeout_seconds=limit
                )
            except McpError as exc:
                data = exc.error.data
                if (
                    first_send
                    and paid is not None
                    and paid.payload.get("type") not in ("hash", "zone")
                    and exc.error.code == CODE_PAYMENT_REQUIRED
                    and isinstance(data, dict)
                ):
                    allow_resend = (
                        data.get("httpStatus", 402) == 402
                        and "problem" not in data
                        and "failure" not in data
                        and rfc8785.dumps(data.get("challenges"))
                        == rfc8785.dumps([paid.challenge.to_dict()])
                    )
                raise

    def order(candidates: Sequence[ChallengeCandidate]) -> Sequence[ChallengeCandidate]:
        nonlocal offered
        if paid is None:
            offered = candidates
            return candidates
        expires = paid.challenge.expires
        if not allow_resend or (expires and datetime.fromisoformat(expires) <= datetime.now(UTC)):
            return []
        return [
            candidate
            for candidate in candidates
            if candidate.method is paid_method and candidate.challenge == paid.challenge.to_core()
        ]

    selected_methods = (
        methods if on_challenge is None else [_reviewed_method(m, on_challenge) for m in methods]
    )
    client = McpClient(PaidSession(), methods=selected_methods, order_challenges=order)
    try:
        return await client.call_tool(name, arguments, timeout=timeout, meta=meta)
    except PaymentOutcomeUnknownError as exc:
        exc.credential = exc.credential or (paid and paid.to_core())
        raise
