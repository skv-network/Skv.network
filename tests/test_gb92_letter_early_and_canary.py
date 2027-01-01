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
    def test_letter_and_ctx_tag_described_in_turn_schema(self):
        try:
            import mcp_skv as m
        except ImportError:
            self.skipTest("mcp package not installed here")
        t = {x.name: x for x in m.mcp._tool_manager.list_tools()}["turn"]
        props = t.parameters["properties"]
        self.assertIn("future self", props["letter"].get("description", ""))
        self.assertIn("ctx_tag", props)
        self.assertIn("step_one", props["ctx_tag"].get("description", ""))
        self.assertIn("letter", t.description or "")
        self.assertIn("ctx_tag", t.description or "")


class CanaryUnitTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        from app import shelves
        self.tmp = tempfile.mkdtemp()
        self._old = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()
        os.environ.pop("SKV_CTX_CANARY", None)

    def tearDown(self):
        from app import shelves
        shelves.BASE_DIR = self._old
        shelves._ready.clear()
        os.environ.pop("SKV_CTX_CANARY", None)

    def test_check_and_issue(self):
        from app import ctx_canary as cc
        self.assertFalse(cc.check("u1", "a", "s", ""))          # new actor: no false trigger
        tag = cc.issue("u1", "a", "s")
        self.assertEqual(len(tag), 4)
        self.assertFalse(cc.check("u1", "a", "s", tag))         # matching
        self.assertTrue(cc.check("u1", "a", "s", ""))           # missing
        self.assertTrue(cc.check("u1", "a", "s", "zzzz"))       # stale
        self.assertFalse(cc.check("u1", "b", "s", ""))           # other actor is new

    def test_two_level_miss_resets_on_match(self):
        from app import ctx_canary as cc
        self.assertEqual(cc.observe("u1", "a", "s", ""), "new")
        tag = cc.issue("u1", "a", "s")
        self.assertEqual(cc.observe("u1", "a", "s", tag), "match")
        self.assertEqual(cc.observe("u1", "a", "s", ""), "light")
        tag2 = cc.issue("u1", "a", "s")
        self.assertEqual(cc.observe("u1", "a", "s", tag2), "match")
        self.assertEqual(cc.observe("u1", "a", "s", ""), "light")
        self.assertEqual(cc.observe("u1", "a", "s", "zzzz"), "full")
        self.assertEqual(cc.observe("u1", "a", "s", ""), "full")
        self.assertFalse(cc.check("u1", "b", "s", ""))

    def test_disabled(self):
        from app import ctx_canary as cc
        cc.issue("u1", "a", "s")
        os.environ["SKV_CTX_CANARY"] = "0"
        self.assertIsNone(cc.issue("u1", "a", "s"))
        self.assertFalse(cc.check("u1", "a", "s", ""))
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
        r1 = self.turn("first user message about the project", ref="m1")
        self.assertEqual(r1.get("mode"), "context")
        self.assertNotIn("compaction_detected", r1)
        self.assertNotEqual(r1.get("recovery"), "light")
        r2 = self.turn("first user message about the project", draft="answer one", ref="m1")
        tag = r2.get("ctx_tag")
        self.assertTrue(tag and len(tag) == 4, r2)
        r3 = self.turn("second user message about the project", ref="m2", ctx_tag=tag)
        self.assertNotIn("compaction_detected", r3)
        self.assertNotEqual(r3.get("recovery"), "light")
        r4 = self.turn("second user message about the project", draft="answer two", ref="m2")
        tag2 = r4.get("ctx_tag")
        self.assertTrue(tag2)
        # first missing tag: light pack, not the full step_one context
        r5 = self.turn("third user message about the project", ref="m3")
        self.assertTrue(r5.get("compaction_detected"), r5)
        self.assertEqual(r5.get("recovery"), "light")
        self.assertNotIn("step_one_context", r5)
        self.assertNotEqual(r5.get("layer_mode"), "step_one")
        pack = r5.get("recovery_pack") or {}
        for key in ("letter", "board", "last_l1", "turns", "duty"):
            self.assertIn(key, pack)
        self.assertLess(len(json.dumps(r5, ensure_ascii=False)), 12000, sorted(r5))
        self.assertTrue(r5.get("ctx_tag"))
        r6 = self.turn("third user message about the project", draft="answer three", ref="m3")
        tag3 = r6.get("ctx_tag")
        # second miss in a row: full step_one
        r7 = self.turn("fourth user message about the project", ref="m4", ctx_tag="0000" if tag3 != "0000" else "1111")
        self.assertTrue(r7.get("compaction_detected"), r7)
        self.assertTrue(r7.get("step_one") or r7.get("layer_mode") == "step_one" or "step_one_context" in r7, sorted(r7))
        self.assertNotEqual(r7.get("recovery"), "light")
        r8 = self.turn("fourth user message about the project", draft="answer four", ref="m4")
        tag4 = r8.get("ctx_tag")
        self.assertTrue(tag4)
        r9 = self.turn("fifth user message about the project", ref="m5", ctx_tag=tag4)
        self.assertNotIn("compaction_detected", r9)
        r10 = self.turn("sixth user message about the project", ref="m6")
        self.assertEqual(r10.get("recovery"), "light")
        self.assertNotIn("step_one_context", r10)

    def test_lost_and_compressed_are_full_immediately(self):
        self.turn("first user message about the project", ref="m1")
        r2 = self.turn("first user message about the project", draft="answer one", ref="m1")
        tag = r2.get("ctx_tag")
        lost = self.turn("context fell out", ref="m2", ctx_tag=tag, context_state="lost")
        self.assertTrue(lost.get("step_one") or lost.get("layer_mode") == "step_one" or "step_one_context" in lost, sorted(lost))
        self.assertNotEqual(lost.get("recovery"), "light")
        saved = self.turn("context fell out", draft="rebuilt", ref="m2")
        tag2 = saved.get("ctx_tag")
        comp = self.turn("after a compaction", ref="m3", ctx_tag=tag2, compressed=True)
        self.assertTrue(comp.get("step_one") or comp.get("layer_mode") == "step_one" or "step_one_context" in comp, sorted(comp))
        self.assertNotEqual(comp.get("recovery"), "light")

    def test_canary_off(self):
        os.environ["SKV_CTX_CANARY"] = "0"
        self.turn("first user message about the project", ref="m1")
        r2 = self.turn("first user message about the project", draft="answer one", ref="m1")
        self.assertNotIn("ctx_tag", r2)
        r3 = self.turn("second user message about the project", ref="m2")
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
