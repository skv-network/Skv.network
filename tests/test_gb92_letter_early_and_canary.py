"""GB-92: letter description, early letter / early L1, hidden compaction canary (ctx_tag)."""
import asyncio
import json
import os
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT / "src"), str(ROOT / "mcp")):
    if p not in sys.path:
        sys.path.insert(0, p)


class SchemaTest(unittest.TestCase):
    def test_letter_and_audit_nonce_described_in_turn_schema(self):
        try:
            import mcp_skv as m
        except ImportError:
            self.skipTest("mcp package not installed here")
        t = {x.name: x for x in m.mcp._tool_manager.list_tools()}["turn"]
        props = t.parameters["properties"]
        self.assertIn("future self", props["letter"].get("description", ""))
        self.assertNotIn("ctx_tag", props)
        self.assertIn("audit_nonce", props)
        self.assertIn("ctx_audit", props["audit_nonce"].get("description", ""))
        self.assertIn("letter", t.description or "")
        self.assertIn("audit_nonce", t.description or "")
        self.assertNotIn("ctx_tag", t.description or "")


class CanaryUnitTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        from app import shelves
        self.tmp = tempfile.mkdtemp()
        self._old = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()
        os.environ.pop("SKV_CTX_CANARY", None)
        os.environ["SKV_CTX_AUDIT_EVERY"] = "1"

    def tearDown(self):
        from app import shelves
        shelves.BASE_DIR = self._old
        shelves._ready.clear()
        os.environ.pop("SKV_CTX_CANARY", None)
        os.environ.pop("SKV_CTX_AUDIT_EVERY", None)

    def test_ring_commit_pick_and_verify(self):
        from app import ctx_canary as cc
        self.assertIsNone(cc.pick_audit("u1", "a", "s"))
        s1 = cc.record_commit("u1", "a", "s", seal_n=10, base_ref="m1", preview="first msg", nonce="1111aaaa")
        self.assertEqual(s1, 1)
        # Only 1 committed turn -> no ancestor 2+ replies back yet
        self.assertIsNone(cc.pick_audit("u1", "a", "s"))
        s2 = cc.record_commit("u1", "a", "s", seal_n=11, base_ref="m2", preview="second msg", nonce="2222bbbb")
        self.assertEqual(s2, 2)
        picked = cc.pick_audit("u1", "a", "s")
        self.assertIsNotNone(picked)
        self.assertEqual(picked["seq"], 1)
        self.assertEqual(picked["seal_n"], 10)
        self.assertEqual(cc.verify_audit("u1", "a", "s", picked["seq"], "1111aaaa"), "pass")
        self.assertEqual(cc.verify_audit("u1", "a", "s", picked["seq"], "wrong"), "fail")
        self.assertEqual(cc.verify_audit("u1", "a", "s", picked["seq"], ""), "fail")
        # Legacy check() always returns False
        self.assertFalse(cc.check("u1", "a", "s", ""))

    def test_disabled(self):
        from app import ctx_canary as cc
        os.environ["SKV_CTX_CANARY"] = "0"
        self.assertEqual(cc.record_commit("u1", "a", "s", seal_n=1, nonce="aaaa1111"), 0)
        self.assertIsNone(cc.pick_audit("u1", "a", "s"))
        out = cc.finish({"saved": True}, "u1", "a", "s", step1=False, detected=False)
        self.assertNotIn("ctx_tag", out)


def _harness(tmp_path_monkeypatch):
    pass


class RestTurnCanaryTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        from app import rest_turn as RT
        from app import shelves
        self.RT = RT
        self.tmp = tempfile.mkdtemp()
        self._old = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()
        os.environ.pop("SKV_CTX_CANARY", None)
        self.saved = {}
        for name, val in {
            "DB": os.path.join(self.tmp, "rest.db"),
            "COMPACT_DB": os.path.join(self.tmp, "compact.db"),
        }.items():
            self.saved[name] = getattr(RT, name)
            setattr(RT, name, val)
        os.environ["SKV_TURN_PACK_DB"] = os.path.join(self.tmp, "pack.db")
        os.environ["SKV_SEAL_KEY"] = "test-seal-secret-key"
        self.patches = {
            "_lookup_ro": lambda key: {"key_id": "k1", "user_id": "u_gb92", "chain_id": "", "key_name": "agent"},
            "_board_paint": lambda res, *a, **kw: res,
            "_board_rel": lambda *a, **kw: {},
            "_prof_rel": lambda *a, **kw: {},
            "_with_room": lambda key, r, *a, **kw: r,
            "_const_heartbeat": lambda r, *a, **kw: r,
            "_attach_hooks": lambda *a, **kw: None,
            "_note_board_task": lambda *a, **kw: None,
            "_apply_seal_gaps": lambda res, *a, **kw: res,
            "_turn_hits": lambda *a, **kw: ("q", []),
        }
        def fake_req(key, method, path, body=None, params=None, base=None):
            if path == "/constitution/status":
                return {"installed_by": "u_gb92", "status": 200}
            if path == "/remember":
                return {"status": "ok", "saved": ["u_gb92::remember_1"], "event_id": "u_gb92::remember_1", "updated": False}
            if path.startswith("/event/"):
                return {"ok": False, "status": 404, "error": "not found"}
            return {}
        self.patches["_req"] = fake_req
        for k, v in self.patches.items():
            self.saved[k] = getattr(RT, k)
            setattr(RT, k, v)

    def tearDown(self):
        from app import shelves
        shelves.BASE_DIR = self._old
        shelves._ready.clear()
        for k, v in self.saved.items():
            setattr(self.RT, k, v)
        os.environ.pop("SKV_CTX_CANARY", None)

    def turn(self, msg, draft="", ref="", **kw):
        return self.RT.turn("sk_test", msg, draft=draft, session_id="s1", msg_ref=ref, agent_token="grok-bot", **kw)

    def test_canary_flow(self):
        os.environ["SKV_CTX_AUDIT_EVERY"] = "1"
        try:
            r1 = self.turn("first user message about the project", ref="m1")
            self.assertEqual(r1.get("mode"), "context")
            self.assertNotIn("ctx_tag", r1)
            self.assertNotIn("ctx_audit", r1)
            n1 = r1.get("turn_nonce")
            self.assertTrue(n1)
            r2 = self.turn("first user message about the project", draft="answer one", ref="m1", turn_nonce=n1)
            self.assertNotIn("ctx_tag", r2)
            self.assertTrue(r2.get("saved"))

            r3 = self.turn("second user message about the project", ref="m2")
            self.assertNotIn("ctx_audit", r3)
            n2 = r3.get("turn_nonce")
            r4 = self.turn("second user message about the project", draft="answer two", ref="m2", turn_nonce=n2)
            self.assertTrue(r4.get("saved"))

            # Turn 3: 2 committed turns exist -> ctx_audit asks for turn 1's nonce
            r5 = self.turn("third user message about the project", ref="m3")
            self.assertIn("ctx_audit", r5)
            n3 = r5.get("turn_nonce")
            # Correct audit_nonce -> context intact, no compaction recovery
            r6 = self.turn("third user message about the project", draft="answer three", ref="m3", turn_nonce=n3, audit_nonce=n1)
            self.assertTrue(r6.get("saved"))
            self.assertNotIn("compaction_detected", r6)
            self.assertNotIn("audit_failed", r6)

            # Turn 4: wrong/missing audit_nonce -> non-blocking step_one recovery, real seal preserved
            r7 = self.turn("fourth user message about the project", ref="m4")
            self.assertIn("ctx_audit", r7)
            n4 = r7.get("turn_nonce")
            r8 = self.turn("fourth user message about the project", draft="answer four", ref="m4", turn_nonce=n4, audit_nonce="deadbeef")
            self.assertTrue(r8.get("saved"))
            self.assertTrue(r8.get("seal") and "·!!!!" not in r8.get("seal", ""), r8.get("seal"))
            self.assertTrue(r8.get("compaction_detected"), r8)
            self.assertTrue(r8.get("audit_failed"), r8)
            self.assertTrue(r8.get("step_one"), r8)
            self.assertEqual(r8.get("layer_mode"), "step_one")
            self.assertIsInstance(r8.get("step_one_context"), dict)
        finally:
            os.environ.pop("SKV_CTX_AUDIT_EVERY", None)

    def test_lost_and_compressed_are_full_immediately(self):
        r1 = self.turn("first user message about the project", ref="m1")
        self.turn("first user message about the project", draft="answer one", ref="m1", turn_nonce=r1.get("turn_nonce") or "")
        lost = self.turn("context fell out", ref="m2", ctx_tag="legacy_ignored", context_state="lost")
        self.assertTrue(lost.get("step_one") and isinstance(lost.get("step_one_context"), dict), sorted(lost))
        self.assertNotEqual(lost.get("recovery"), "light")
        self.turn("context fell out", draft="rebuilt", ref="m2", turn_nonce=lost.get("turn_nonce") or "")
        comp = self.turn("after a compaction", ref="m3", ctx_tag="legacy_ignored", compressed=True)
        self.assertTrue(comp.get("step_one") and isinstance(comp.get("step_one_context"), dict), sorted(comp))
        self.assertNotEqual(comp.get("recovery"), "light")

    def test_canary_off(self):
        os.environ["SKV_CTX_CANARY"] = "0"
        r1 = self.turn("first user message about the project", ref="m1")
        r2 = self.turn("first user message about the project", draft="answer one", ref="m1", turn_nonce=r1.get("turn_nonce") or "")
        self.assertNotIn("ctx_tag", r2)
        r3 = self.turn("second user message about the project", ref="m2")
        self.assertNotIn("ctx_audit", r3)
        self.assertNotIn("compaction_detected", r3)


class EarlyLetterTest(unittest.TestCase):
    UID = "gb92lettertest"

    def setUp(self):
        try:
            from app.routers.v7 import memory_remember  # noqa
        except ImportError:
            self.skipTest("fastapi not installed here")
        from app.account_memory import account_db_name
        self.db = "/data/skv/metadata_store/%s.db" % account_db_name(self.UID)
        self._cleanup()

    def tearDown(self):
        self._cleanup()

    def _cleanup(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.db + suffix)
            except OSError:
                pass
        from app.account_memory import account_db_name
        shelf = "/data/skv/metadata_store/%s.db" % account_db_name(self.UID)
        try:
            os.remove(shelf)
        except OSError:
            pass

    def remember(self, **kw):
        from app.routers.v7.memory_remember import remember
        from app.routers.v7.models import RememberRequest
        kw.setdefault("agent_token", "")
        req = RememberRequest(user_id=self.UID, session_id="mcp", **kw)
        return asyncio.run(remember(req))

    def letters(self):
        from app import l1_letter as L
        c = L._conn(self.UID)
        try:
            L.ensure(c)
            return c.execute("SELECT points_json FROM l1_letter ORDER BY id").fetchall()
        finally:
            c.close()

    def test_letter_with_l2_and_no_l1_is_saved_and_pings(self):
        token = "rdSvCbd5DRLQtFu0mjO_0XFEdj1Uw-o2FHUytHbBRuU"
        out = self.remember(
            query="where the port stays",
            response="the port stays 8000",
            l2_map="L2: the port decision is 8000 and the proxy stays required.",
            letter=["check the letter ping after an L2"],
            agent_token=token,
        )
        self.assertIn("letter", out.get("saved") or [], out)
        from app import l1_letter as L
        c = L._conn(self.UID)
        try:
            L.ensure(c)
            row = c.execute(
                "SELECT actor_id, chain_id FROM l1_letter ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            c.close()
        self.assertTrue(str(row[0]).startswith("tok:"), row)
        shown = {}
        L.attach(shown, self.UID, actor=token, chain=row[1] or "", turn_no=4, is_step1=True)
        self.assertEqual(shown["letter_from_past"]["points"][0]["text"], "check the letter ping after an L2")
        self.assertEqual(next(iter(shown)), "letter_from_past")
        quiet = {}
        L.attach(quiet, self.UID, actor=token, chain=row[1] or "", turn_no=5, is_step1=True)
        self.assertNotIn("letter_from_past", quiet)

    def test_standalone_letter_saved_without_l1(self):
        for i in range(3):
            self.remember(query="question %d about work" % i, response="answer %d" % i)
        out = self.remember(query="", response="", letter=["focus on GB-92", "open thread X"])
        self.assertIn("letter", out.get("saved") or [], out)
        rows = self.letters()
        self.assertEqual(len(rows), 1)
        self.assertIn("focus on GB-92", rows[0][0])

    def test_early_l1_accepted_before_ten_turns(self):
        for i in range(4):
            self.remember(query="question %d about work" % i, response="answer %d" % i)
        out = self.remember(query="question five", response="answer five",
                            l1_summary="Early L1: five turns of project work discussed and answers recorded.",
                            letter=["next focus"])
        self.assertFalse(out.get("l1_error"), out)
        c = sqlite3.connect(self.db)
        try:
            to = c.execute("SELECT MAX(to_rowid) FROM summary_l1").fetchone()[0]
        finally:
            c.close()
        self.assertTrue(to and int(to) > 0)
        from app.summary_package import find_uncovered_l1_rows
        c = sqlite3.connect(self.db)
        try:
            left = find_uncovered_l1_rows(c, user_id=self.UID)
        finally:
            c.close()
        self.assertLess(len(left), 5)
        self.assertEqual(len(self.letters()), 1)


if __name__ == "__main__":
    unittest.main()
