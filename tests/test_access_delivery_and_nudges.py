"""Tests for compact access_registry delivery (step_zero, step_one, turn), cross-line sharing, and nudges."""
import base64
import json
import os
import secrets
import sqlite3
import sys
import tempfile
import unittest

from app import (
    access_registry as ar,
    capture_hints as ch,
    connections,
    ctx_canary,
    session_bootstrap as sb,
    shelves,
    step_one_pack,
    step_zero_lite,
    step_zero_rest,
    turn_layer,
    vault,
    workdesk,
)

MCP_DIR = os.path.join(os.path.dirname(__file__), "..", "mcp")
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)


class TestAccessDeliveryAndNudges(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.shelves_dir = os.path.join(self._tmp.name, "shelves")
        os.makedirs(self.shelves_dir, exist_ok=True)
        self.master_db = os.path.join(self._tmp.name, "shared_master.db")
        self.key_file = os.path.join(self._tmp.name, "master.key")
        with open(self.key_file, "wb") as f:
            f.write(base64.b64encode(secrets.token_bytes(32)))

        self._saved = {
            "sh_dir": shelves.BASE_DIR,
            "vault_db": vault.MASTER_DB,
            "vault_key": vault.KEY_FILE,
            "vault_aead": vault._aead,
        }
        shelves.BASE_DIR = self.shelves_dir
        vault.MASTER_DB = self.master_db
        vault.KEY_FILE = self.key_file
        vault._aead = None
        self.uid_a = "alice@example.com"
        self.uid_b = "bob@example.com"

    def tearDown(self):
        self.assertFalse(str(shelves.BASE_DIR).startswith("/data/skv"))
        self.assertFalse(str(vault.MASTER_DB).startswith("/data/skv"))
        shelves.BASE_DIR = self._saved["sh_dir"]
        vault.MASTER_DB = self._saved["vault_db"]
        vault.KEY_FILE = self._saved["vault_key"]
        vault._aead = self._saved["vault_aead"]
        self._tmp.cleanup()

    def test_cross_line_sharing_and_sync_layers_with_strict_cross_user_isolation(self):
        # Register a connection via Mode A on line1 -> _sync_layers must create access_registry row
        reg = connections.register_connection(
            self.uid_a,
            "line_1",
            conn_id="linear",
            service="Linear",
            base_url="https://api.linear.app",
            purpose="issue tracking",
        )
        self.assertEqual(reg["status"], "pending_secret")
        tok = reg["setup_url"].rsplit("/", 1)[1]

        c = ar.open_account(self.uid_a)
        try:
            rows = ar.list_owner(c, self.uid_a)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["locator"], "[conn:linear]")
            self.assertEqual(rows[0]["status"], "unchecked")
        finally:
            c.close()

        # Completing Mode A setup activates connection AND marks access_registry row 'ok'
        done = connections.complete_setup_token(tok, "lin_api_secret_123456")
        self.assertEqual(done["status"], "active")

        c = ar.open_account(self.uid_a)
        try:
            rows = ar.list_owner(c, self.uid_a)
            self.assertEqual(rows[0]["status"], "ok")
        finally:
            c.close()

        # Standalone Vault secret Mode A setup also works without HTTPS base_url
        st_res = connections.create_vault_setup_token(
            self.uid_a, "line_1", name="ssh_prod", service="Prod SSH", purpose="server admin"
        )
        self.assertTrue(st_res["setup_url"].startswith("https://"))
        st_tok = st_res["setup_url"].rsplit("/", 1)[1]
        st_done = connections.complete_setup_token(st_tok, "ssh_pass_xyz_999")
        self.assertEqual(st_done["vault_ref"], "[vault:ssh_prod]")

        # Line 2 of User A sees both rows; User B sees 0 rows
        c_a = ar.open_account(self.uid_a)
        c_b = ar.open_account(self.uid_b)
        try:
            locs_a = {r["locator"] for r in ar.list_line(c_a, self.uid_a, "line_2")}
            self.assertEqual(locs_a, {"[conn:linear]", "[vault:ssh_prod]"})
            self.assertEqual(ar.list_owner(c_b, self.uid_b), [])
        finally:
            c_a.close()
            c_b.close()

        # workdesk light summary includes access_id and locator across lines
        desk = workdesk.desk_summary(self.uid_a, chain_id="line_2")
        self.assertIn("[conn:linear]", desk)
        self.assertIn("[vault:ssh_prod]", desk)

    def test_step_zero_rest_and_compact_bootstrap_preserve_accesses_under_large_l2(self):
        c = ar.open_account(self.uid_a)
        try:
            for i in range(5):
                ar.add(
                    c, self.uid_a, "line_1",
                    service=f"Service{i}",
                    purpose=f"API integration {i}",
                    locator=f"[vault:svc_{i}]",
                )
        finally:
            c.close()

        # 1) step_zero_rest.build_pages populates service_accesses
        user_db = os.path.join(self.shelves_dir, shelves._name(self.uid_a) + ".db")
        res = step_zero_rest.build_pages(self.uid_a, user_db=user_db, shared_db=self.master_db, chain_id="line_2")
        self.assertTrue(res["ok"], res)
        joined = "\n".join(res["pages"])
        self.assertIn("[vault:svc_0]", joined)
        self.assertIn("[vault:svc_4]", joined)

        # 2) session_bootstrap.fit() shrinks oversized 30KB L2 before dropping accesses
        pkg = {
            "ok": True,
            "continuity": {"raw": "raw " * 200, "l1": "l1 " * 200, "l2": "L2 summary text. " * 2000, "critical": "crit"},
            "board": {"text": "board"},
            "accesses": sb._accesses(self.uid_a, "line_2"),
        }
        fitted = sb.fit(pkg, max_bytes=12000)
        self.assertEqual(len(fitted["accesses"]["records"]), 5)
        self.assertIn("l2", fitted["truncated"])

        # 3) mcp_skv._compact_bootstrap preserves accesses
        import mcp_skv
        compact_str = mcp_skv._compact_bootstrap(fitted)
        compact_obj = json.loads(compact_str)
        self.assertIn("accesses", compact_obj)
        self.assertIn("[vault:svc_0]", json.dumps(compact_obj["accesses"]))

        # 4) step_zero_lite.build includes compact accesses
        lite = step_zero_lite.build(self.uid_a, chain_id="line_2")
        self.assertEqual(lite["accesses"]["count"], 5)
        self.assertIn("[vault:svc_0]", lite["accesses"]["text"])

    def test_turn_delivers_compact_accesses_on_step_one_change_and_keywords_only(self):
        c = ar.open_account(self.uid_a)
        try:
            ar.add(c, self.uid_a, "line_1", service="Stripe", purpose="billing API", locator="[vault:stripe_live]")
        finally:
            c.close()

        # 1) step_one_pack includes compact accesses
        s1 = step_one_pack.build_step_one_package(user=self.uid_a, resp={}, chain_id="line_2")
        self.assertEqual(s1["accesses"]["count"], 1)
        self.assertIn("[vault:stripe_live]", s1["accesses"]["text"])

        # 2) ctx_canary light recovery pack includes compact accesses
        lp = ctx_canary.build_light_pack(self.uid_a, actor="bot", chain="line_2")
        self.assertIn("accesses", lp)
        self.assertTrue(any("[vault:stripe_live]" in x for x in lp["accesses"]))

        # 3) turn_layer.apply_payload: first turn (new version) attaches accesses; next unrelated turn omits it;
        #    keyword turn ("какие у нас доступы?") attaches it; adding a new row attaches it immediately.
        st = {}
        r1 = {}
        turn_layer.apply_payload(r1, {"user": self.uid_a, "state": st, "user_message": "hello"})
        self.assertIn("accesses", r1)
        self.assertTrue(st.get("accesses_ver"))

        r2 = {}
        turn_layer.apply_payload(r2, {"user": self.uid_a, "state": st, "user_message": "tell me a joke"})
        self.assertNotIn("accesses", r2)

        r3 = {}
        turn_layer.apply_payload(r3, {"user": self.uid_a, "state": st, "user_message": "какие у нас доступы и API keys?"})
        self.assertIn("accesses", r3)

        c = ar.open_account(self.uid_a)
        try:
            ar.add(c, self.uid_a, "line_2", service="GitHub", purpose="repos", locator="[vault:gh_pat]")
        finally:
            c.close()

        r4 = {}
        turn_layer.apply_payload(r4, {"user": self.uid_a, "state": st, "user_message": "unrelated ping"})
        self.assertIn("accesses", r4)
        self.assertTrue(any("[vault:gh_pat]" in x for x in r4["accesses"]))

    def test_nudge_fires_for_unregistered_vault_secret_and_stops_after_access_add(self):
        user_db = os.path.join(self.shelves_dir, shelves._name(self.uid_a) + ".db")
        c = ar.open_account(self.uid_a)
        c.close()

        st = {}
        hint = ch.suggest(
            {"active_project": "skv"},
            {"user": self.uid_a, "user_db": user_db, "answer": "Saved token as [vault:new_bot] for alerts."},
            st,
            turn_no=1,
        )
        self.assertIn("[vault:new_bot]", hint)
        self.assertIn("access_add", hint)

        # Register the row in access_registry -> nudge must stop
        c = ar.open_account(self.uid_a)
        try:
            ar.add(c, self.uid_a, "line_1", service="NewBot", purpose="alerts", locator="[vault:new_bot]")
        finally:
            c.close()

        st2 = {}
        hint2 = ch.suggest(
            {"active_project": "skv"},
            {"user": self.uid_a, "user_db": user_db, "answer": "Using [vault:new_bot] for alerts."},
            st2,
            turn_no=2,
        )
        self.assertEqual(hint2, "")

    def test_strictly_english_prompt_no_false_service_nudge(self):
        st = {}
        hint = ch.suggest(
            {"active_project": "skv"},
            {"user": self.uid_a, "message": "Strictly per-user isolation: connected to nothing yet."},
            st,
            turn_no=1,
        )
        self.assertNotIn("Strictly", hint)


if __name__ == "__main__":
    unittest.main()
