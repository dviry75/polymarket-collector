"""Polymarket protocol V2 support: IDs, discovery, balances, signing.

Fixtures are real BTC 5m markets from 2026-11-24: 1795542900 (v1) and the
13:00-13:05 ET V2 test market 1795543200.  Nothing here touches the network,
the live DB or credentials; the signing test uses a throwaway local key.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest

from eth_account import Account

from live.market_discovery import _outcomes, _protocol_version, refresh_btc_5m_markets
from live.market_resolution import _winner
from live.protocol_version import (
    asset_protocol_version,
    conditional_asset_type,
    is_v2_asset_id,
    market_protocol_version,
    normalize_protocol_version,
)
from live.repository import LiveRepository
from tests.test_order_attempt_logging import (
    FakeTradingClient,
    entry_order,
    environment,
    rows,
    stop_order,
)

V1_YES = "8537420814116388320130665740368224833618960125572003682870564811334532448480"
V2_YES = "798179898617452349377818383492013402217559367369383810129520465787159052288"
V2_NO = "798179898617452349377818383492013402217559367369383810129520465787159052289"
V2_CONDITION = "0x01c3c0f9e4a02e50a09237576d84139573000000000000000000000000000000"
EXCHANGE_V1 = "0xE111180000d2663C0091e4f400237545B87B996B"
EXCHANGE_V3 = "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"


def _real_v1_ids() -> tuple[str, str]:
    # A real CTF token pair (keccak-derived) from btc-updown-5m-1795544100.
    return (
        "45088025664844905349055781707914441000533024156591436272087814645850850559818",
        "39356085027700772049614064794729282175120283577489338884117194515029321911280",
    )


def v2_market(**overrides):
    market = {
        "version": "v2",
        "condition_id": V2_CONDITION,
        "outcomes": {
            "yes": {"label": "Up", "token_id": V2_YES, "position_id": V2_YES, "price": "1"},
            "no": {"label": "Down", "token_id": V2_NO, "position_id": V2_NO, "price": "0"},
        },
        "state": {"closed": True, "accepting_orders": True},
        "trading": {},
    }
    market.update(overrides)
    return market


def v1_market(**overrides):
    yes, no = _real_v1_ids()
    market = {
        "version": "v1",
        "condition_id": "0xabc",
        "outcomes": {
            "yes": {"label": "Up", "token_id": yes, "position_id": None, "price": "0"},
            "no": {"label": "Down", "token_id": no, "position_id": None, "price": "1"},
        },
        "state": {"closed": True},
        "trading": {},
    }
    market.update(overrides)
    return market


class AssetIdNamespaceTests(unittest.TestCase):
    def test_real_ids_are_classified(self):
        yes, no = _real_v1_ids()
        self.assertTrue(is_v2_asset_id(V2_YES))
        self.assertTrue(is_v2_asset_id(V2_NO))
        self.assertFalse(is_v2_asset_id(yes))
        self.assertEqual(asset_protocol_version(V2_YES), "v2")
        self.assertEqual(asset_protocol_version(yes), "v1")
        self.assertIsNone(asset_protocol_version("yes-token"))
        self.assertIsNone(asset_protocol_version(""))
        self.assertIsNone(asset_protocol_version("0"))

    def test_rule_matches_the_installed_sdk_signer(self):
        try:
            from polymarket._internal.protocol import is_v2_position_id
        except ImportError:  # pragma: no cover - SDK older than V2 support
            self.skipTest("installed polymarket-client has no V2 support")
        for asset_id in (V2_YES, V2_NO, *_real_v1_ids(), V1_YES):
            self.assertEqual(is_v2_asset_id(asset_id), is_v2_position_id(asset_id), asset_id)

    def test_conditional_asset_type(self):
        self.assertEqual(conditional_asset_type(V2_YES), "CONDITIONAL-V2")
        self.assertEqual(conditional_asset_type(_real_v1_ids()[0]), "CONDITIONAL")

    def test_normalize_protocol_version(self):
        self.assertEqual(normalize_protocol_version("V2"), "v2")
        self.assertEqual(normalize_protocol_version("v1"), "v1")
        self.assertIsNone(normalize_protocol_version("v3"))
        self.assertIsNone(normalize_protocol_version(None))

    def test_market_protocol_version_from_stored_row(self):
        self.assertEqual(
            market_protocol_version({"raw_market_info": '{"protocol_version": "v2"}'}), "v2"
        )
        self.assertIsNone(market_protocol_version({"raw_market_info": "{}"}))
        self.assertIsNone(market_protocol_version({"raw_market_info": "not-json"}))


class DiscoveryOutcomeTests(unittest.TestCase):
    def test_v2_uses_position_ids(self):
        market = v2_market()
        market["outcomes"]["yes"]["token_id"] = "stale-clob-token"
        self.assertEqual(_outcomes(market), (V2_YES, V2_NO, True))

    def test_v1_uses_token_ids(self):
        yes, no = _real_v1_ids()
        self.assertEqual(_outcomes(v1_market()), (yes, no, True))

    def test_declared_version_must_match_id_namespace(self):
        yes, _no = _real_v1_ids()
        wrong = v2_market()
        wrong["outcomes"]["yes"]["position_id"] = yes
        self.assertFalse(_outcomes(wrong)[2])
        mislabelled = v1_market()
        mislabelled["outcomes"]["yes"]["token_id"] = V2_YES
        self.assertFalse(_outcomes(mislabelled)[2])

    def test_unknown_version_fails_closed(self):
        self.assertEqual(_outcomes(v2_market(version="v3")), (None, None, False))

    def test_missing_version_is_inferred_from_ids(self):
        market = v2_market()
        market.pop("version")
        self.assertEqual(_protocol_version(market), ("v2", "inferred_from_asset_id"))
        self.assertEqual(_protocol_version(v2_market()), ("v2", "gamma_version"))


class ResolutionWinnerTests(unittest.TestCase):
    def test_v2_winner_is_the_position_id(self):
        market = v2_market()
        market["outcomes"]["yes"]["token_id"] = "stale-clob-token"
        self.assertEqual(_winner(market), (V2_YES, "Up"))

    def test_v1_winner_and_missing_version(self):
        self.assertEqual(_winner(v1_market()), (_real_v1_ids()[1], "Down"))
        legacy = v1_market()
        legacy.pop("version")
        self.assertEqual(_winner(legacy), (_real_v1_ids()[1], "Down"))
        self.assertIsNone(_winner(v1_market(version="v9")))


class _DiscoveryClient:
    def __init__(self, market):
        self.market = market

    async def get_event(self, *, slug):
        return {
            "slug": slug,
            "series": [{"slug": "btc-up-or-down-5m"}],
            "markets": [self.market],
            "schedule": {},
            "trading": {},
        }

    async def get_order_book(self, *, token_id):
        return {
            "asset_id": token_id,
            "market": self.market["condition_id"],
            "tick_size": "0.01",
            "min_order_size": "5",
        }

    async def close(self):
        return None


class DiscoveryStorageTests(unittest.TestCase):
    def _run(self, market):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        repo = LiveRepository(Path(temporary.name) / "discovery.sqlite3")
        repo.migrate()
        found = asyncio.run(refresh_btc_5m_markets(repo, client=_DiscoveryClient(market)))
        with repo.connect() as conn:
            stored = [dict(row) for row in conn.execute("SELECT * FROM live_markets")]
        return found, stored

    def test_v2_market_is_stored_verified_with_version(self):
        found, stored = self._run(v2_market(state={"closed": False, "accepting_orders": True}))
        self.assertTrue(found)
        row = stored[0]
        self.assertEqual(row["yes_token_id"], V2_YES)
        self.assertEqual(row["token_mapping_status"], "verified")
        self.assertEqual(market_protocol_version(row), "v2")

    def test_unknown_version_is_not_stored(self):
        found, stored = self._run(v2_market(version="v3"))
        self.assertEqual(found, [])
        self.assertEqual(stored, [])


class RecordingClient(FakeTradingClient):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.balance_calls: list[dict] = []

    async def get_balance_allowance(self, **kwargs):
        self.balance_calls.append(kwargs)
        return await super().get_balance_allowance(**kwargs)


class AdapterProtocolTests(unittest.TestCase):
    def test_sell_balance_check_uses_conditional_v2_for_v2_positions(self):
        client = RecordingClient()
        temporary, _base, _strategy, adapter = environment(client)
        self.addCleanup(temporary.cleanup)
        asyncio.run(adapter.create_order(stop_order(token_id=V2_YES)))
        self.assertEqual(client.balance_calls[0]["asset_type"], "CONDITIONAL-V2")
        self.assertEqual(client.balance_calls[0]["token_id"], V2_YES)

    def test_sell_balance_check_keeps_conditional_for_v1(self):
        client = RecordingClient()
        temporary, _base, _strategy, adapter = environment(client)
        self.addCleanup(temporary.cleanup)
        yes, _no = _real_v1_ids()
        asyncio.run(adapter.create_order(stop_order(token_id=yes)))
        self.assertEqual(client.balance_calls[0]["asset_type"], "CONDITIONAL")

    def test_authoritative_token_balance_uses_conditional_v2(self):
        from live.reconciliation_stability import authoritative_token_balance

        client = RecordingClient()
        temporary, _base, _strategy, adapter = environment(client)
        self.addCleanup(temporary.cleanup)
        asyncio.run(authoritative_token_balance(adapter, V2_YES))
        self.assertEqual(client.balance_calls[-1]["asset_type"], "CONDITIONAL-V2")

    def test_collateral_query_is_unchanged(self):
        client = RecordingClient()
        temporary, _base, _strategy, adapter = environment(client)
        self.addCleanup(temporary.cleanup)
        asyncio.run(adapter.get_balance())
        self.assertEqual(client.balance_calls[-1], {"asset_type": "COLLATERAL", "token_id": None})

    def test_protocol_mismatch_blocks_before_signing(self):
        client = RecordingClient()
        temporary, base, _strategy, adapter = environment(client)
        self.addCleanup(temporary.cleanup)
        yes, _no = _real_v1_ids()
        result = asyncio.run(
            adapter.create_order(entry_order(token_id=yes, protocol_version="v2"))
        )
        self.assertEqual(result["failure_reason"], "PROTOCOL_VERSION_MISMATCH")
        self.assertEqual(result["submission_state"], "NOT_SUBMITTED")
        self.assertEqual(client.post_calls, 0)
        self.assertEqual(client.balance_calls, [])
        self.assertEqual(rows(base), [])

    def test_matching_protocol_is_submitted(self):
        client = RecordingClient()
        temporary, _base, _strategy, adapter = environment(client)
        self.addCleanup(temporary.cleanup)
        result = asyncio.run(
            adapter.create_order(entry_order(token_id=V2_YES, protocol_version="v2"))
        )
        self.assertNotEqual(result.get("failure_reason"), "PROTOCOL_VERSION_MISMATCH")
        self.assertEqual(client.post_calls, 1)

    def test_missing_protocol_keeps_previous_behaviour(self):
        client = RecordingClient()
        temporary, _base, _strategy, adapter = environment(client)
        self.addCleanup(temporary.cleanup)
        asyncio.run(adapter.create_order(entry_order(token_id=V2_YES)))
        self.assertEqual(client.post_calls, 1)


class OfflineSigningTests(unittest.TestCase):
    """The installed SDK must sign V2 for ExchangeV3 (v3) and V1 as before."""

    def setUp(self):
        try:
            from polymarket._internal.actions.orders.orders import create_unsigned_order
            from polymarket._internal.actions.orders.typed_data import build_order_typed_data
            from polymarket._internal.actions.orders.context import resolve_order_exchange_address
            from polymarket._internal.environment import get_environment_config
            from polymarket.environments import PRODUCTION
        except ImportError:  # pragma: no cover - SDK older than V2 support
            self.skipTest("installed polymarket-client has no V2 order signing")
        self.create_unsigned_order = create_unsigned_order
        self.build_order_typed_data = build_order_typed_data
        self.resolve = resolve_order_exchange_address
        self.environment = get_environment_config(PRODUCTION)

    def _typed_data(self, asset_id, side="BUY"):
        from polymarket._internal.actions.orders.types import OrderDraft

        account = Account.create()
        # BUY offers pUSD for shares; SELL offers 5 shares for >= $3.30.
        offered, requested = (
            (3_800_000, 5_000_000) if side == "BUY" else (5_000_000, 3_300_000)
        )
        draft = OrderDraft(
            chain_id=137,
            exchange_address=self.resolve(
                self.environment, asset_id=asset_id, neg_risk=False
            ),
            expiration=0,
            funder_address=account.address,
            offered_amount=offered,
            order_type="FAK" if side == "SELL" else "GTC",
            side=side,
            signer=account.address,
            requested_amount=requested,
            asset_id=asset_id,
        )
        unsigned = self.create_unsigned_order(
            draft, wallet=account.address, wallet_type="EOA"
        )
        return self.build_order_typed_data(unsigned), account

    def test_v2_order_is_signed_for_exchange_v3(self):
        typed, account = self._typed_data(V2_YES)
        self.assertEqual(typed["domain"]["version"], "3")
        self.assertEqual(typed["domain"]["verifyingContract"].lower(), EXCHANGE_V3.lower())
        self.assertEqual(typed["message"]["tokenId"], int(V2_YES))
        signed = Account.sign_typed_data(account.key, full_message=typed)
        self.assertEqual(len(signed.signature), 65)

    def test_v2_sell_is_signed_for_exchange_v3(self):
        # Split exits (2026-12-13) sell the managed 5 shares of a V2 market.
        typed, account = self._typed_data(V2_YES, side="SELL")
        self.assertEqual(typed["domain"]["version"], "3")
        self.assertEqual(typed["domain"]["verifyingContract"].lower(), EXCHANGE_V3.lower())
        self.assertEqual(typed["message"]["tokenId"], int(V2_YES))
        self.assertEqual(int(typed["message"]["side"]), 1)  # SELL
        signed = Account.sign_typed_data(account.key, full_message=typed)
        self.assertEqual(len(signed.signature), 65)

    def test_v1_order_is_signed_as_before(self):
        typed, _account = self._typed_data(_real_v1_ids()[0])
        self.assertEqual(typed["domain"]["version"], "2")
        self.assertEqual(typed["domain"]["verifyingContract"].lower(), EXCHANGE_V1.lower())


if __name__ == "__main__":
    unittest.main()
