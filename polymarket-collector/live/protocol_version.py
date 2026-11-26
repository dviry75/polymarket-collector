"""Polymarket protocol V1 (CTF) / V2 asset identifiers.

Polymarket runs two market protocols side by side.  V1 (CTF) outcome tokens
are keccak-derived ERC-1155 IDs; V2 outcome positions live in the
PositionManager and use a structured uint256 whose bits 40..103 are always
zero.  ``polymarket-client`` decides by that same namespace rule which exchange
an order is signed for (CTF Exchange, domain version "2", or ExchangeV3,
domain version "3") and the CLOB needs ``CONDITIONAL`` vs ``CONDITIONAL-V2`` for
balance/allowance queries.  This module keeps one copy of the rule so market
discovery, balance checks and order submission agree with the signer.
"""

from __future__ import annotations

import re
from typing import Any

PROTOCOL_V1 = "v1"
PROTOCOL_V2 = "v2"
KNOWN_PROTOCOL_VERSIONS = frozenset((PROTOCOL_V1, PROTOCOL_V2))

ASSET_TYPE_CONDITIONAL_V1 = "CONDITIONAL"
ASSET_TYPE_CONDITIONAL_V2 = "CONDITIONAL-V2"

_UINT256_MAX = (1 << 256) - 1
# Mirrors polymarket._internal.protocol._V2_RESERVED_BITS_MASK (0.20.x).
_V2_RESERVED_BITS_MASK = ((1 << 64) - 1) << 40
_DECIMAL_ID = re.compile(r"[0-9]+\Z")


def _parse_asset_id(asset_id: Any) -> int | None:
    raw = str(asset_id or "").strip()
    if not _DECIMAL_ID.fullmatch(raw):
        return None
    value = int(raw)
    if value <= 0 or value > _UINT256_MAX:
        return None
    return value


def is_v2_asset_id(asset_id: Any) -> bool:
    """True when the ID is in the protocol V2 position-ID namespace."""

    value = _parse_asset_id(asset_id)
    return value is not None and (value & _V2_RESERVED_BITS_MASK) == 0


def asset_protocol_version(asset_id: Any) -> str | None:
    """``v1``/``v2`` for a valid decimal asset ID, ``None`` otherwise."""

    if _parse_asset_id(asset_id) is None:
        return None
    return PROTOCOL_V2 if is_v2_asset_id(asset_id) else PROTOCOL_V1


def conditional_asset_type(asset_id: Any) -> str:
    """CLOB ``asset_type`` for an outcome balance/allowance query."""

    return (
        ASSET_TYPE_CONDITIONAL_V2
        if is_v2_asset_id(asset_id)
        else ASSET_TYPE_CONDITIONAL_V1
    )


def normalize_protocol_version(value: Any) -> str | None:
    """Return ``v1``/``v2`` for a Gamma ``version`` value, else ``None``."""

    raw = getattr(value, "value", value)
    text = str(raw or "").strip().lower()
    return text if text in KNOWN_PROTOCOL_VERSIONS else None


def outcome_asset_id(outcome: dict[str, Any], version: str) -> str | None:
    """The CLOB asset ID of one outcome for the market's protocol version.

    Polymarket: V2 markets trade by ``positionIds``, V1 by ``clobTokenIds``,
    chosen by ``version`` even when both fields are present.
    """

    key = "position_id" if version == PROTOCOL_V2 else "token_id"
    return str(outcome.get(key) or "") or None


def market_protocol_version(market: dict[str, Any]) -> str | None:
    """Protocol version recorded for a stored ``live_markets`` row."""

    raw = market.get("raw_market_info")
    if isinstance(raw, str):
        import json

        try:
            raw = json.loads(raw or "{}")
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    return normalize_protocol_version(raw.get("protocol_version"))


__all__ = [
    "ASSET_TYPE_CONDITIONAL_V1",
    "ASSET_TYPE_CONDITIONAL_V2",
    "KNOWN_PROTOCOL_VERSIONS",
    "PROTOCOL_V1",
    "PROTOCOL_V2",
    "asset_protocol_version",
    "conditional_asset_type",
    "is_v2_asset_id",
    "market_protocol_version",
    "normalize_protocol_version",
    "outcome_asset_id",
]
