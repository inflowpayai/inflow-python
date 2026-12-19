"""Managed Solana terms shared by Buyer and Seller, without external wallet dependencies."""

import re
from typing import TypeGuard

from x402.schemas import PaymentRequirements, SupportedKind

_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _owner(value: object) -> TypeGuard[str]:
    if not isinstance(value, str) or not 32 <= len(value) <= 44:
        return False
    number = 0
    for char in value:
        digit = _BASE58.find(char)
        if digit < 0:
            return False
        number = number * 58 + digit
    leading_zeroes = len(value) - len(value.lstrip("1"))
    return leading_zeroes + (number.bit_length() + 7) // 8 == 32


def _units(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch("[1-9][0-9]{0,19}", value):
        return 0
    return int(value)


def supports_transfer_terms(requirement: PaymentRequirements, kind: SupportedKind) -> bool:
    if not requirement.network.startswith("solana:"):
        return True
    if requirement.extra.get("ataCreationRequired", False) is not False:
        return False
    splits = requirement.extra.get("splits", [])
    if splits == []:
        return True
    limit = (kind.extra or {}).get("maxSplits")
    if (
        requirement.scheme != "exact"
        or kind.x402_version != 2
        or kind.scheme != requirement.scheme
        or kind.network != requirement.network
        or type(limit) is not int
        or not isinstance(splits, list)
        or len(splits) > min(8, limit)
        or not _owner(requirement.pay_to)
    ):
        return False
    remaining = _units(requirement.amount)
    if not 0 < remaining < 2**64:
        return False
    owners = {requirement.pay_to}
    for split in splits:
        if not isinstance(split, dict) or split.get("ataCreationRequired", False) is not False:
            return False
        owner = split.get("payTo")
        amount = _units(split.get("amount"))
        memo = split.get("memo", "")
        if (
            not _owner(owner)
            or owner in owners
            or not 0 < amount < remaining
            or not isinstance(memo, str)
            or len(memo.encode()) > 566
        ):
            return False
        owners.add(owner)
        remaining -= amount
    return True
