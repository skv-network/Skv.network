"""Hermetic unit tests for SKV Vault (encryption at rest, reveal links, audit log, scrub).

Never touches production /data/skv or host keys; runs entirely inside TemporaryDirectory.
"""
import base64
import hashlib
import json
import os
import secrets
import sqlite3
import tempfile
import unittest

from app import vault


class VaultHermeticTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_db = vault.MASTER_DB
        self._old_key = vault.KEY_FILE
        self._old_aead = vault._aead
        vault.MASTER_DB = os.path.join(self._tmp.name, "shared_master.db")
        vault.KEY_FILE = os.path.join(self._tmp.name, "master.key")
        vault._aead = None
        with open(vault.KEY_FILE, "wb") as f:
            f.write(base64.b64encode(secrets.token_bytes(32)))
        self.uid = "alice@example.com"

    def tearDown(self):
        self.assertFalse(vault.MASTER_DB.startswith("/data/skv"))
        vault.MASTER_DB = self._old_db
        vault.KEY_FILE = self._old_key
        vault._aead = self._old_aead
        self._tmp.cleanup()

    def test_put_list_delete_and_ciphertext_at_rest(self):
        val = "selftest_" + secrets.token_hex(12)
        res = vault.put(self.uid, "vault_selftest", val, note="self-test")
        self.assertEqual(res["ref"], "[vault:vault_selftest]")
        listed = vault.listing(self.uid)
        self.assertTrue(any(s["name"] == "vault_selftest" for s in listed))
        self.assertNotIn(val, json.dumps(listed))
        # DB holds ciphertext only
        c = sqlite3.connect(vault.MASTER_DB)
        try:
            n = c.execute(
                "SELECT COUNT(*) FROM vault_secrets WHERE CAST(ct AS TEXT) LIKE ? OR note LIKE ?",
                ("%" + val + "%", "%" + val + "%"),
            ).fetchone()[0]
        finally:
            c.close()
        self.assertEqual(n, 0)
        self.assertTrue(vault.delete(self.uid, "vault_selftest"))
        self.assertFalse(vault.delete(self.uid, "vault_selftest"))

    def test_reveal_link_requires_owner_session_and_single_open(self):
        val = "rev_" + secrets.token_hex(10)
        vault.put(self.uid, "k1", val)
        link = vault.create_reveal(self.uid, "k1", ttl_s=120, require_login=False)
        self.assertTrue(link["single_open"])
        self.assertTrue(link["require_login"])
        tok = link["url"].rsplit("/", 1)[1]
        # Token is hashed in DB
        c = sqlite3.connect(vault.MASTER_DB)
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM vault_reveals WHERE token_hash=?", (tok,)).fetchone()[0], 0)
        finally:
            c.close()
        # Unauthenticated open is blocked and does not consume
        st, got = vault.open_reveal(tok, session_user="")
        self.assertEqual((st, got), ("login_required", None))
        # Wrong user is forbidden and does not consume
        st, got = vault.open_reveal(tok, session_user="bob@example.com")
        self.assertEqual((st, got), ("forbidden", None))
        # Owner opens once
        st, got = vault.open_reveal(tok, session_user=self.uid)
        self.assertEqual((st, got), ("ok", val))
        # Second open is gone
        st, got = vault.open_reveal(tok, session_user=self.uid)
        self.assertEqual((st, got), ("gone", None))

    def test_transient_reveal_wipes_payload_after_open(self):
        tv = "transient_" + secrets.token_hex(8)
        link = vault.create_transient_reveal(self.uid, "temp_tok", tv, ttl_s=120)
        self.assertTrue(link["transient"])
        self.assertTrue(link["require_login"])
        tok = link["url"].rsplit("/", 1)[1]
        st, got = vault.open_reveal(tok, session_user=self.uid)
        self.assertEqual((st, got), ("ok", tv))
        st2, got2 = vault.open_reveal(tok, session_user=self.uid)
        self.assertEqual((st2, got2), ("gone", None))
        c = sqlite3.connect(vault.MASTER_DB)
        try:
            ct = c.execute(
                "SELECT payload_ct FROM vault_reveals WHERE token_hash=?",
                (hashlib.sha256(tok.encode()).hexdigest(),),
            ).fetchone()[0]
        finally:
            c.close()
        self.assertIsNone(ct)

    def test_scrub_moves_secret_into_vault(self):
        fake = "sk_" + secrets.token_hex(16)
        cleaned, names = vault.scrub(self.uid, f"my key is {fake} keep it")
        self.assertEqual(len(names), 1)
        self.assertNotIn(fake, cleaned)
        self.assertIn(f"[vault:{names[0]}]", cleaned)


if __name__ == "__main__":
    unittest.main()
