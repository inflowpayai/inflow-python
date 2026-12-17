"""InFlow's payment policy for MCP tool calls."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from typing import Protocol

import rfc8785
from mcp.types import CallToolResult
from mpp.extensions.mcp import McpClient, McpToolResult
from mpp.extensions.mcp.constants import META_CREDENTIAL
from mpp.extensions.mcp.types import MCPChallenge, MCPCredential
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


def _terms(challenge: MCPChallenge) -> bytes:
    terms = challenge.to_dict()
    terms.pop("description", None)
    return rfc8785.dumps(terms)


def _candidate_terms(candidate: ChallengeCandidate) -> bytes:
    challenge = candidate.challenge
    return _terms(MCPChallenge.from_core(challenge, challenge.realm, expires=challenge.expires))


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
    paid: bytes | None = None
    offered: Sequence[ChallengeCandidate] = ()
    paid_method: ClientMethod | None = None

    class PaidSession:
        async def call_tool(
            self,
            name: str,
            arguments: WireObject | None,
            *,
            meta: WireObject | None = None,
            read_timeout_seconds: float | None = None,
        ) -> CallToolResult:
            nonlocal paid, paid_method
            if paid is None and meta is not None and META_CREDENTIAL in meta:
                paid = _terms(
                    MCPCredential.from_dict(object_value(meta[META_CREDENTIAL])).challenge
                )
                paid_method = next(
                    (
                        candidate.method
                        for candidate in offered
                        if _candidate_terms(candidate) == paid
                    ),
                    None,
                )
            limit = (
                timedelta(seconds=read_timeout_seconds)
                if read_timeout_seconds is not None
                else None
            )
            return await session.call_tool(name, arguments, meta=meta, read_timeout_seconds=limit)

    def order(candidates: Sequence[ChallengeCandidate]) -> Sequence[ChallengeCandidate]:
        nonlocal offered
        if paid is None:
            offered = candidates
            return candidates
        # pympp can skip candidates after ordering. Compare with the credential it sent.
        return [
            candidate
            for candidate in candidates
            if candidate.method is paid_method and _candidate_terms(candidate) == paid
        ]

    selected_methods = (
        methods if on_challenge is None else [_reviewed_method(m, on_challenge) for m in methods]
    )
    client = McpClient(PaidSession(), methods=selected_methods, order_challenges=order)
    return await client.call_tool(name, arguments, timeout=timeout, meta=meta)
