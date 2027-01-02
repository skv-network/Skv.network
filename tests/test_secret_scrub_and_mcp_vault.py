"""Secret scrub parity, prefix coverage, no-leak verification, and MCP vault_inject + const_bind tests."""
import base64
import importlib.util
import json
import os
import pathlib
import secrets
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from app import access_registry as ar, const_bind, memory_v2, secret_scrub as src_scrub, shelves, vault

ROOT = pathlib.Path(__file__).resolve().parents[1]
MCP_DIR = str(ROOT / "mcp")
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)


def _load_mcp_scrub():
    spec = importlib.util.spec_from_file_location("mcp_secret_scrub_mod", str(ROOT / "mcp" / "secret_scrub.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSecretScrubAndMcpVault(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.master_db = os.path.join(self._tmp.name, "shared_master.db")
        self.key_file = os.path.join(self._tmp.name, "master.key")
        self.cb_db = os.path.join(self._tmp.name, "cb.db")
        self.shelves_dir = os.path.join(self._tmp.name, "shelves")
        os.makedirs(self.shelves_dir, exist_ok=True)
        with open(self.key_file, "wb") as f:
            f.write(base64.b64encode(secrets.token_bytes(32)))

        self._saved = {
            "vault_db": vault.MASTER_DB,
            "vault_key": vault.KEY_FILE,
            "vault_aead": vault._aead,
            "cb_db": const_bind.DB,
            "sh_dir": shelves.BASE_DIR,
        }
        vault.MASTER_DB = self.master_db
        vault.KEY_FILE = self.key_file
        vault._aead = None
        const_bind.DB = self.cb_db
        shelves.BASE_DIR = self.shelves_dir

    def tearDown(self):
        self.assertFalse(str(vault.MASTER_DB).startswith("/data/skv"))
        self.assertFalse(str(const_bind.DB).startswith("/data/skv"))
        vault.MASTER_DB = self._saved["vault_db"]
        vault.KEY_FILE = self._saved["vault_key"]
        vault._aead = self._saved["vault_aead"]
        const_bind.DB = self._saved["cb_db"]
        shelves.BASE_DIR = self._saved["sh_dir"]
        self._tmp.cleanup()

    def test_secret_scrub_src_and_mcp_byte_identical(self):
        src_bytes = (ROOT / "src" / "app" / "secret_scrub.py").read_bytes()
        mcp_bytes = (ROOT / "mcp" / "secret_scrub.py").read_bytes()
        self.assertEqual(src_bytes, mcp_bytes)

    def test_all_secret_prefixes_scrubbed_everywhere(self):
        mcp_scrub = _load_mcp_scrub()
        skint_sig = "abcdef0123456789abcdef0123456789"
        samples = [
            ("sk_" + "a1b2c3d4" * 4, "a1b2c3d4a1b2c3d4"),
            ("skurl_" + "f0e1d2c3" * 4, "f0e1d2c3f0e1d2c3"),
            (f"skint_dGVzd1.1798873000.{skint_sig}", skint_sig),
            ("pza_live_1234567890abcdef", "1234567890abcdef"),
            ("github_pat_" + "AbCdEf0123456789_" * 2, "AbCdEf0123456789"),
            ("sk-proj-" + "XyZ9876543210abcdef1234", "XyZ9876543210"),
            ("xai-" + "A1B2C3D4E5F6G7H8I9J0K1", "A1B2C3D4E5F6G7H8"),
            ("AIza" + "SyB1234567890abcdefghijklmnopqrstuv", "SyB1234567890"),
            ("AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
            ("123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw", "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"),
            ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U", "dozjgNryP4J3jVmNHl0w5N"),
            ("-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj\n-----END PRIVATE KEY-----", "MIIEvQIBADANBgkqhkiG9w0"),
            ("https://skv.network/s/AbCdEfGhIjKlMnOpQrStUvWxYz012345", "AbCdEfGhIjKlMnOpQrStUvWxYz012345"),
        ]
        for token, frag in samples:
            text = f"score=0.95 date=2027-01-02 secret={token} end"
            s1 = src_scrub.scrub(text)
            s2 = mcp_scrub.scrub(text)
            self.assertEqual(s1, s2)
            self.assertNotIn(frag, s1, f"src_scrub leaked {token}")
            self.assertIn("0.95", s1)
            self.assertIn("2027-01-02", s1)

            m = memory_v2.mask_text(text)
            self.assertNotIn(frag, m, f"memory_v2.mask_text leaked {token}")
            self.assertIn("0.95", m)

            v_text, v_names = vault.scrub("alice@example.com", text)
            self.assertNotIn(frag, v_text, f"vault.scrub leaked {token}")
            self.assertTrue(len(v_names) >= 1, f"vault.scrub missed {token}")
            self.assertIn("0.95", v_text)

    def test_no_secret_leakage_in_vault_log_or_access_registry(self):
        raw_secret = "sk_" + secrets.token_hex(16)
        cleaned, names = vault.scrub("alice@example.com", f"Use key {raw_secret} for prod")
        self.assertNotIn(raw_secret, cleaned)
        self.assertIn(f"[vault:{names[0]}]", cleaned)

        # vault_log never contains plaintext
        logs = vault.history("alice@example.com", 50)
        self.assertNotIn(raw_secret, json.dumps(logs))

        # access_registry rejects raw secrets
        c = ar.open_account("alice@example.com")
        try:
            with self.assertRaises(ValueError):
                ar.add(c, "alice@example.com", "line_1", service="Prod", purpose=raw_secret, locator=f"[vault:{names[0]}]")
        finally:
            c.close()

    def test_mcp_vault_inject_actions_and_const_gate_ack(self):
        import mcp_skv

        # 1) const_bind.gate_needed does NOT gate read-only / Mode A / reveal / registry actions
        for act in ("list", "vault_list", "access_list", "access_add", "access_check", "reveal"):
            self.assertFalse(const_bind.gate_needed("vault_inject", {"action": act}), act)
        self.assertFalse(const_bind.gate_needed("vault_inject", {"action": "store", "secret_value": ""}))
        self.assertFalse(const_bind.gate_needed("vault_inject", {"action": "register", "secret_value": ""}))
        # Outbound call remains gated when path is not a read path
        self.assertTrue(const_bind.gate_needed("vault_inject", {"action": "call", "connection": "stripe", "path": "/v1/charges"}))

        # 2) Verify MCP vault_inject routes new actions cleanly to REST and forwards ack
        calls = []

        def fake_req(method, path, body=None, **_kw):
            calls.append((method, path, body))
            if path == "/connections":
                return {"connections": [{"conn_id": "linear"}]}
            if path == "/vault":
                return {"secrets": [{"name": "stripe_live"}]}
            if path == "/board/accesses":
                return {"ok": True, "records": [{"access_id": "a_1"}]}
            if path == "/vault/setup":
                return {"ok": True, "setup_url": "https://skv.network/v/setup/tok123"}
            if path == "/vault/reveal":
                return {"url": "https://skv.network/s/rev123", "require_login": True, "ttl_s": 300}
            if path == "/connections/call":
                return {"status": 200, "ack_seen": (body or {}).get("ack")}
            return {"ok": True}

        def _parse(res: str) -> dict:
            if isinstance(res, str) and res.startswith("[C:") and "\n" in res:
                res = res.split("\n", 1)[1]
            return json.loads(res)

        wrapped_vi = mcp_skv.mcp._tool_manager._tools["vault_inject"].fn
        old_cb_db = getattr(mcp_skv._CB, "DB", None)
        if mcp_skv._CB is not None:
            mcp_skv._CB.DB = self.cb_db
        try:
            with (
                patch.object(mcp_skv, "_req", side_effect=fake_req),
                patch.object(mcp_skv, "_caller_id", return_value="alice@example.com"),
                patch.object(mcp_skv._CB, "enabled", return_value=True),
            ):
                # Even with stale constitution (no prior ack), read-only actions succeed without gate
                out_list = _parse(wrapped_vi(action="list"))
                self.assertIn("connections", out_list)
                self.assertIn("vault_secrets", out_list)
                self.assertIn("accesses", out_list)

                out_vlist = _parse(wrapped_vi(action="vault_list"))
                self.assertEqual(out_vlist["secrets"][0]["name"], "stripe_live")

                out_setup = _parse(wrapped_vi(action="store", name="ssh_prod", service="Prod", purpose="admin"))
                self.assertIn("/v/setup/", out_setup["setup_url"])

                out_rev = _parse(wrapped_vi(action="reveal", name="stripe_live", ttl_s=300))
                self.assertTrue(out_rev["require_login"])

                out_al = _parse(wrapped_vi(action="access_list"))
                self.assertTrue(out_al["ok"])

                out_aa = _parse(wrapped_vi(action="access_add", service="Stripe", purpose="billing", name="stripe_live"))
                self.assertTrue(out_aa["ok"])

                out_ac = _parse(wrapped_vi(action="access_check", access_id="a_1", status="ok", body="verified"))
                self.assertTrue(out_ac["ok"])

                # Outbound call without ack hits constitution gate when stale
                stale_out = wrapped_vi(action="call", connection="linear", purpose="create issue", path="/graphql")
                self.assertIn('"gate":"constitution"', stale_out)

                # Retry with keyword ack="const" passes gate and forwards ack to REST
                ok_kw = _parse(wrapped_vi(action="call", connection="linear", purpose="create issue", path="/graphql", ack="const"))
                self.assertEqual(ok_kw["ack_seen"], "const")

                # Positional ack also binds cleanly through _cb_wrap
                ok_pos = _parse(wrapped_vi("", "create issue", "", "POST", "", "const", "call", None, "linear", "/graphql"))
                self.assertEqual(ok_pos["ack_seen"], "const")
        finally:
            if mcp_skv._CB is not None and old_cb_db is not None:
                mcp_skv._CB.DB = old_cb_db


if __name__ == "__main__":
    unittest.main()
