"""Public market identity selection; never fall back between protocol fields."""
import json
import re

V2_MASK = ((1 << 64) - 1) << 40


class ProtocolError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def decoded_array(value, code="INVALID_OUTCOME_IDS"):
    try:
        result = json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError):
        raise ProtocolError(code) from None
    if not isinstance(result, list):
        raise ProtocolError(code)
    return result


def asset_protocol(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,78}", value):
        raise ProtocolError("INVALID_ASSET_ID")
    number = int(value)
    if not 0 < number < 1 << 256:
        raise ProtocolError("INVALID_ASSET_ID")
    return "v2" if number & V2_MASK == 0 else "v1"


def pair_version(tokens):
    if len(tokens) != 2:
        raise ProtocolError("MISSING_OUTCOME_IDS")
    versions = {asset_protocol(token) for token in tokens}
    if len(versions) != 1:
        raise ProtocolError("ASSET_PROTOCOL_MISMATCH")
    if int(tokens[0]) == int(tokens[1]):
        raise ProtocolError("IDENTICAL_OUTCOME_IDS")
    return versions.pop()


def market_identity(market):
    version = market.get("version")
    if version is None:
        # A V1 market can also expose precomputed V2 IDs. Without a declaration,
        # conflicting structural evidence is ambiguous, never a fallback choice.
        inferred = {pair_version(decoded_array(market[field]))
                    for field in ("clobTokenIds", "positionIds")
                    if market.get(field) is not None}
        if not inferred:
            raise ProtocolError("MISSING_OUTCOME_IDS")
        if len(inferred) != 1:
            raise ProtocolError("AMBIGUOUS_PROTOCOL_VERSION")
        version = inferred.pop()
    elif version not in ("v1", "v2"):
        raise ProtocolError("UNKNOWN_PROTOCOL_VERSION")
    field = "positionIds" if version == "v2" else "clobTokenIds"
    if market.get(field) is None:
        raise ProtocolError("MISSING_OUTCOME_IDS")
    tokens = decoded_array(market[field])
    if pair_version(tokens) != version:
        raise ProtocolError("ASSET_PROTOCOL_MISMATCH")
    labels = decoded_array(market.get("outcomes"), "INVALID_OUTCOME_LABELS")
    if len(labels) != 2 or not all(isinstance(label, str) for label in labels):
        raise ProtocolError("INVALID_OUTCOME_LABELS")
    mapping = {label.strip().lower(): token for label, token in zip(labels, tokens, strict=True)}
    if set(mapping) != {"up", "down"}:
        raise ProtocolError("INVALID_OUTCOME_LABELS")
    return version, mapping["up"], mapping["down"]
