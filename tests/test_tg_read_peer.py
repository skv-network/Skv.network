"""Telegram read peers use real Telethon InputPeer types, and reads stay ungated."""
from __future__ import annotations

import asyncio
import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
if os.path.isdir("/app/app") and "/app" not in sys.path:
    sys.path.append("/app")

try:
    from telethon.tl.types import InputPeerChannel, InputPeerChat, InputPeerUser
except ImportError:
    InputPeerChannel = InputPeerChat = InputPeerUser = None


class TestMatchAndPublic(unittest.TestCase):
    def test_title_and_username(self):
        from app.telegram_store import match_allowed_chat, public_chat

        rows = [
            {"peer_id": 1, "peer_title": "DUCK SUPPORT", "peer_username": "duckvpns_support", "access_hash": 99},
            {"peer_id": 2, "peer_title": "Other", "peer_username": "other", "access_hash": 7},
            {"peer_id": 3, "peer_title": "Other Desk", "peer_username": "", "access_hash": 8},
        ]
        hit, cands = match_allowed_chat(rows, "@DuckVPNs_Support")
        self.assertEqual(hit["peer_id"], 1)
        self.assertIsNone(cands)
        hit, cands = match_allowed_chat(rows, "duck support")
        self.assertEqual(hit["peer_id"], 1)
        self.assertIsNone(cands)
        hit, cands = match_allowed_chat(rows, "other")
        self.assertEqual(hit["peer_id"], 2)
        self.assertIsNone(cands)
        hit, cands = match_allowed_chat(rows, "ot")
        self.assertIsNone(hit)
        self.assertEqual({c["peer_id"] for c in cands}, {2, 3})
        hit, cands = match_allowed_chat(rows, "missing")
        self.assertIsNone(hit)
        self.assertEqual(cands, [])
        self.assertNotIn("access_hash", public_chat(rows[0]))

    def test_reads_are_not_irreversible(self):
        from app import const_bind as CB

        self.assertTrue(CB.gate_needed("vault_inject", {}))
        self.assertFalse(CB.gate_needed("vault_inject", {"path": "/messages?x=1"}))
        self.assertFalse(CB.gate_needed("vault_inject", {"path": "/search"}))
        self.assertTrue(CB.gate_needed("vault_inject", {"path": "/drafts"}))
        self.assertTrue(CB.gate_needed("vault_inject", {"path": "/drafts/confirm"}))


class TestRealInputPeer(unittest.TestCase):
    def setUp(self):
        if InputPeerUser is None:
            self.skipTest("telethon is not installed here")

    def test_user_channel_and_chat(self):
        from app.telegram_worker import build_input_peer

        user = build_input_peer({
            "peer_id": 6072434654,
            "peer_type": "user",
            "access_hash": "1234567890123456789",
            "peer_username": "duckvpns_support",
        })
        self.assertIsInstance(user, InputPeerUser)
        self.assertEqual(user.user_id, 6072434654)
        self.assertEqual(user.access_hash, 1234567890123456789)

        named = build_input_peer({
            "peer_id": 5,
            "peer_type": "user",
            "access_hash": None,
            "peer_username": "@someone",
        })
        self.assertEqual(named, "someone")

        channel = build_input_peer({
            "peer_id": -1009876543210,
            "peer_type": "channel",
            "access_hash": -55,
        })
        self.assertIsInstance(channel, InputPeerChannel)
        self.assertEqual(channel.channel_id, 9876543210)
        self.assertEqual(channel.access_hash, -55)

        chat = build_input_peer({"peer_id": -42, "peer_type": "chat"})
        self.assertIsInstance(chat, InputPeerChat)
        self.assertEqual(chat.chat_id, 42)

    def test_stored_hash_skips_the_dialog_refresh(self):
        from app.telegram_worker import resolve_input_peer

        class Quiet:
            async def get_dialogs(self, limit=300):
                raise AssertionError("dialog refresh is only the last resort")

            async def get_entity(self, name):
                raise AssertionError("username lookup is only a fallback")

        chat = {
            "peer_id": 6072434654,
            "peer_type": "user",
            "access_hash": 222,
            "peer_username": "duckvpns_support",
        }
        peer = asyncio.run(resolve_input_peer(Quiet(), chat, "owner", "chain", "telegram_personal"))
        self.assertIsInstance(peer, InputPeerUser)
        self.assertEqual(peer.user_id, 6072434654)
        self.assertEqual(peer.access_hash, 222)

    def test_hash_round_trip_stays_exact(self):
        from app.telegram_worker import _hash_as_text
        from app.telegram_store import _hash_or_none

        raw = 2**60 + 17
        text = _hash_as_text({"peer_id": 1, "access_hash": raw})["access_hash"]
        self.assertIsInstance(text, str)
        self.assertEqual(_hash_or_none(text), raw)


if __name__ == "__main__":
    unittest.main()
