"""Saved Messages is on by default and uses a real InputPeerSelf. Nothing is sent."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
if os.path.isdir("/app/app") and "/app" not in sys.path:
    sys.path.append("/app")

try:
    from telethon.tl.types import InputPeerSelf
except ImportError:
    InputPeerSelf = None


class TestSavedAliases(unittest.TestCase):
    def test_exact_names_only(self):
        from app.telegram_worker import is_saved_alias, saved_public_chat

        for name in ("Saved Messages", "избранное", "@saved", "ME", "self"):
            self.assertTrue(is_saved_alias(name), name)
        self.assertFalse(is_saved_alias("saved later"))
        self.assertFalse(is_saved_alias(1001))
        self.assertFalse(is_saved_alias("meow"))
        chat = saved_public_chat()
        self.assertEqual(chat["peer_title"], "Saved Messages")
        self.assertTrue(chat["allow_read"])
        self.assertTrue(chat["allow_draft"])
        self.assertNotIn("access_hash", chat)

    def test_reads_stay_open_and_drafts_stay_gated(self):
        from app import const_bind as CB

        self.assertFalse(CB.gate_needed("vault_inject", {"path": "/messages"}))
        self.assertFalse(CB.gate_needed("vault_inject", {"path": "/search"}))
        self.assertFalse(CB.gate_needed("vault_inject", {"path": "/chats"}))
        self.assertTrue(CB.gate_needed("vault_inject", {"path": "/drafts"}))
        self.assertTrue(CB.gate_needed("vault_inject", {"path": "/drafts/confirm"}))

    def test_file_rules(self):
        from app.telegram_worker import SAVED_FILE_MAX, describe_attachment

        fd, path = tempfile.mkstemp(prefix="skv-saved-")
        os.close(fd)
        try:
            with open(path, "wb") as fh:
                fh.write(b"hello")
            meta = describe_attachment(path)
            self.assertEqual(meta["kind"], "path")
            self.assertEqual(meta["size"], 5)
        finally:
            os.remove(path)

        big = tempfile.mktemp(prefix="skv-saved-big-")
        open(big, "wb").close()
        try:
            os.truncate(big, SAVED_FILE_MAX + 1)
            with self.assertRaises(ValueError):
                describe_attachment(big)
        finally:
            os.remove(big)

        with self.assertRaises(ValueError):
            describe_attachment("http://127.0.0.1/secret")
        with self.assertRaises(ValueError):
            describe_attachment("http://10.1.1.1/file")
        with self.assertRaises(ValueError):
            describe_attachment("/run/skv_vault/master.key")
        with self.assertRaises(ValueError):
            describe_attachment("notes.txt")


class TestInputPeerSelf(unittest.TestCase):
    def setUp(self):
        if InputPeerSelf is None:
            self.skipTest("telethon is not installed here")

    def test_saved_peer_is_input_peer_self(self):
        from app.telegram_worker import saved_input_peer

        peer = saved_input_peer()
        self.assertIsInstance(peer, InputPeerSelf)


if __name__ == "__main__":
    unittest.main()
