"""Letter to future self: store with L1, show twice, include in next package, never trim."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest

from app import l1_letter as L
from app import shelves, summary_package as SP
from app import duty_now as DN


class LetterStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()
        self.uid = "u_letter"

    def tearDown(self):
        L.drop_pending_ping()
        shelves.BASE_DIR = self._orig
        shelves._ready.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_caps_five_short_points(self):
        pts, close = L.parse_letter(["a", "b", "c", "d", "e", "f"])
        self.assertEqual(pts, ["a", "b", "c", "d", "e"])
        pts, close = L.parse_letter({"close": ["done", "carried"], "points": ["next focus"]})
        self.assertEqual(pts, ["next focus"])
        self.assertEqual(close, ["done", "carried"])

    def test_long_point_survives_whole(self):
        """GB-95: no length cap on a letter point (owner decision); only the 5-point cap stays."""
        long_a = "длинный пункт письма " + ("подробность " * 60)
        long_b = "second long point " + ("detail " * 90)
        self.assertGreater(len(long_a), 600)
        self.assertGreater(len(long_b), 600)
        pts, _ = L.parse_letter([long_a, {"text": long_b}])
        self.assertEqual(pts, [long_a.strip(), long_b.strip()])
        L.save(self.uid, actor="grok-bot", chain="ch1", l1_sid="s-long", letter=[long_a, long_b], turn_no=5)
        r = {}
        L.attach(r, self.uid, actor="grok-bot", chain="ch1", turn_no=6, is_step1=True)
        self.assertEqual([p["text"] for p in r["letter_from_past"]["points"]], [long_a.strip(), long_b.strip()])
        prev = L.prev_for_package(self.uid, actor="grok-bot", chain="ch1")
        self.assertEqual([p["text"] for p in prev["points"]], [long_a.strip(), long_b.strip()])

    def test_save_and_show_first_then_fifth(self):
        L.save(self.uid, actor="grok-build", chain="ch1", l1_sid="s1",
               letter=["unfinished X", "risk Y"], turn_no=10)
        r1 = {}
        L.attach(r1, self.uid, actor="grok-build", chain="ch1", turn_no=11, is_step1=True)
        self.assertIn("letter_from_past", r1)
        self.assertEqual(len(r1["letter_from_past"]["points"]), 2)
        r2 = {}
        L.attach(r2, self.uid, actor="grok-build", chain="ch1", turn_no=12, is_step1=True)
        self.assertNotIn("letter_from_past", r2)
        r3 = {}
        L.attach(r3, self.uid, actor="grok-build", chain="ch1", turn_no=15, is_step1=True)
        self.assertIn("letter_from_past", r3)
        r4 = {}
        L.attach(r4, self.uid, actor="grok-build", chain="ch1", turn_no=19, is_step1=True)
        self.assertNotIn("letter_from_past", r4)
        r10 = {}
        L.attach(r10, self.uid, actor="grok-build", chain="ch1", turn_no=20, is_step1=True)
        self.assertIn("letter_from_past", r10)
        self.assertEqual(next(iter(r10)), "letter_from_past")
        self.assertEqual(r10["letter_from_past"]["points"][0]["text"], "unfinished X")
        r11 = {}
        L.attach(r11, self.uid, actor="grok-build", chain="ch1", turn_no=21, is_step1=True)
        self.assertNotIn("letter_from_past", r11)
        r_s2 = {}
        L.attach(r_s2, self.uid, actor="grok-build", chain="ch1", turn_no=11, is_step1=False)
        self.assertNotIn("letter_from_past", r_s2)

    def test_revise_does_not_mark_or_skip_letter(self):
        L.save(self.uid, actor="grok-bot", chain="ch1", l1_sid="s1", letter=["still open"], turn_no=10)
        failed = {"verdict": "revise", "saved": False, "seal": None}
        L.attach(failed, self.uid, actor="grok-bot", chain="ch1", turn_no=11, is_step1=True)
        self.assertNotIn("letter_from_past", failed)
        row = L._conn(self.uid)
        try:
            got = row.execute("SELECT shown_first, shown_fifth FROM l1_letter").fetchone()
        finally:
            row.close()
        self.assertEqual(tuple(got), (0, 0))
        ok = {}
        L.attach(ok, self.uid, actor="grok-bot", chain="ch1", turn_no=11, is_step1=True)
        self.assertIn("letter_from_past", ok)

    def _flags(self):
        c = L._conn(self.uid)
        try:
            L.ensure(c)
            row = c.execute(
                "SELECT shown_first, shown_fifth, shown_reset, shown_tenth FROM l1_letter"
            ).fetchone()
        finally:
            c.close()
        return tuple(row)

    def test_save_does_not_consume_ping_context_does(self):
        L.save(self.uid, actor="grok-bot", chain="ch1", l1_sid="s1", letter=["still open"], turn_no=2118)
        save = {"verdict": "pass", "saved": True, "seal": "#3459"}
        L.attach(save, self.uid, actor="grok-bot", chain="ch1", turn_no=2119, is_step1=True)
        self.assertNotIn("letter_from_past", save)
        self.assertEqual(self._flags(), (0, 0, 0, 0))
        ctx = {"mode": "context"}
        L.attach(ctx, self.uid, actor="grok-bot", chain="ch1", turn_no=2119, is_step1=True)
        self.assertEqual(next(iter(ctx)), "letter_from_past")
        self.assertEqual(ctx["letter_from_past"]["points"][0]["text"], "still open")
        self.assertEqual(self._flags()[0], 2119)

    def test_context_with_verdict_still_delivers(self):
        L.save(self.uid, actor="grok-bot", chain="ch1", l1_sid="s1", letter=["still open"], turn_no=10)
        both = {"mode": "context+seal", "verdict": "pass", "seal": "late"}
        L.attach(both, self.uid, actor="grok-bot", chain="ch1", turn_no=11, is_step1=True)
        self.assertEqual(next(iter(both)), "letter_from_past")
        self.assertEqual(self._flags()[0], 11)

    def test_mark_rolls_back_when_letter_is_stripped(self):
        L.save(self.uid, actor="grok-bot", chain="ch1", l1_sid="s1", letter=["still open"], turn_no=10)
        ctx = {"mode": "context", "facts": []}
        L.attach(ctx, self.uid, actor="grok-bot", chain="ch1", turn_no=11, is_step1=True)
        self.assertEqual(self._flags()[0], 11)
        ctx.pop("letter_from_past", None)
        self.assertFalse(L.release_if_undelivered(ctx))
        self.assertEqual(self._flags(), (0, 0, 0, 0))
        again = {"mode": "context"}
        L.attach(again, self.uid, actor="grok-bot", chain="ch1", turn_no=11, is_step1=True)
        self.assertEqual(next(iter(again)), "letter_from_past")
        self.assertEqual(self._flags()[0], 11)
        late = {"seal": "S"}
        late["letter_from_past"] = again.pop("letter_from_past")
        self.assertTrue(L.release_if_undelivered(late))
        self.assertEqual(next(iter(late)), "letter_from_past")
        self.assertEqual(self._flags()[0], 11)

    def test_prev_letter_in_package_and_carry_hint(self):
        c = L._conn(self.uid)
        L.ensure(c)
        c.execute(
            "INSERT INTO l1_letter (actor_id, chain_id, l1_sid, points_json, created_turn, created_at) "
            "VALUES (?,?,?,?,?,?)",
            ("c", "", "old", json.dumps([{"text": "stale risk", "status": "carried", "carry": 3}]), 1, "t"),
        )
        c.commit()
        c.close()
        prev_c = L.prev_for_package(self.uid, actor="c")
        self.assertTrue(prev_c.get("suggest_board"))
        self.assertEqual(prev_c["suggest_board"][0]["text"], "stale risk")

    def test_l1_how_and_draft_include_letter(self):
        self.assertIn("previous letter", SP.OPEN_TAILS_HOW)
        self.assertIn("letter=", SP.OPEN_TAILS_HOW)
        L.save(self.uid, actor="x", letter=["focus next"], l1_sid="sid1")
        pkg = {"instruction": "L1", "turns": [], "source_event_ids": ["e1"],
               "prev_letter": L.prev_for_package(self.uid, actor="x")}
        items = DN.collect({"summary_due": {"l1": "due", "l1_package": pkg, "l1_pending": 10}}, {})
        out = DN._render(items[0], {}, 0)
        self.assertIn(SP.OPEN_TAILS_HOW, out["draft"]["how"])
        self.assertNotIn("prev_letter", out["draft"])
        self.assertEqual(pkg["prev_letter"]["points"][0]["text"], "focus next")

    def test_token_save_name_attach_and_created_turn(self):
        token = "rdSvCbd5DRLQtFu0mjO_0XFEdj1Uw-o2FHUytHbBRuU"
        c = L._conn(self.uid)
        c.execute(
            "CREATE TABLE IF NOT EXISTS agents ("
            "id TEXT, key_id TEXT, chain_id TEXT, name TEXT, display_name TEXT, "
            "role TEXT, token_hash TEXT, client_hint TEXT, created_at TEXT, "
            "last_seen_at TEXT, session_id TEXT, status TEXT, status_note TEXT)"
        )
        c.execute(
            "INSERT INTO agents (id, name, token_hash, chain_id, key_id) VALUES (?,?,?,?,?)",
            ("grok-bot", "grok-bot", hashlib.sha256(token.encode()).hexdigest(), "ch_bot", "k1"),
        )
        c.commit()
        c.close()
        saved = L.save(self.uid, actor=token, chain="ch_other", l1_sid="s-bot",
                       letter=["unfinished promise"], turn_no=42)
        self.assertIsNotNone(saved)
        row = L._conn(self.uid).execute(
            "SELECT actor_id, created_turn FROM l1_letter ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertNotEqual(row[0], token)
        self.assertTrue(str(row[0]).startswith("tok:"))
        self.assertEqual(row[1], 42)
        named = L.save(self.uid, actor="grok-bot", chain="ch_bot", l1_sid="s-name",
                       letter=["named point"], turn_no=43)
        self.assertIsNotNone(named)
        r_name, r_tok = {}, {}
        L.attach(r_name, self.uid, actor="grok-bot", chain="ch_bot", turn_no=44, is_step1=True)
        self.assertIn("letter_from_past", r_name)
        L.attach(r_tok, self.uid, actor=token, chain="ch_bot", turn_no=45, is_step1=True)
        self.assertNotIn("letter_from_past", r_tok)


class LetterNeverTrimmed(unittest.TestCase):
    def test_dumps_keeps_summary_due_letter_and_ids(self):
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))
        import common as C
        long_ids = ",".join("remember_%d" % i for i in range(80))
        letter = {"from_l1": "s1", "points": [{"text": "unfinished promise " + ("x" * 80), "status": "open", "carry": 0}]}
        obj = {
            "seal": "S",
            "duty_now": {
                "kind": "l1",
                "do": "MANDATORY L1 " + ("stage " * 40),
                "draft": {"how": [SP.OPEN_TAILS_HOW], "source_event_ids": long_ids.split(","),
                          "prev_letter": letter, "instruction": "full instruction " + ("y" * 40)},
            },
            "summary_due": {"l1": "due", "l1_source_event_ids": long_ids, "l1_package": {"instruction": "pkg"}},
            "letter_from_past": letter,
            "facts": [{"fact": "z" * 4000}],
            "window_map": [{"text": "w" * 3000}],
        }
        raw = C._dumps(obj, limit=4000)
        parsed = json.loads(raw)
        self.assertIn("summary_due", parsed)
        self.assertNotIn("summary_due", parsed.get("_dropped_keys") or [])
        self.assertEqual(parsed["letter_from_past"]["points"][0]["text"], letter["points"][0]["text"])
        self.assertNotIn("…(trimmed)", parsed["duty_now"]["do"])
        self.assertEqual(parsed["duty_now"]["draft"]["source_event_ids"], long_ids.split(","))
        self.assertIn(SP.OPEN_TAILS_HOW, parsed["duty_now"]["draft"]["how"])

    def test_dumps_keeps_letter_when_l1_package_blows_limit(self):
        """Production path: MCP _dumps after finish, KEEP payload too big, _trimmed true."""
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))
        import common as C
        letter = {
            "from_l1": "mcp_1798383813954888035",
            "points": [
                {"text": "unfinished promise %d" % i, "status": "open", "carry": 0}
                for i in range(5)
            ],
            "created_turn": 0,
        }
        fat_pkg = {
            "instruction": "L1 " + ("stage " * 400),
            "how": [SP.OPEN_TAILS_HOW, "x" * 2000],
            "turns": [{"text": "t" * 400} for _ in range(30)],
            "prev_letter": letter,
            "source_event_ids": ["remember_%d" % i for i in range(40)],
        }
        obj = {
            "seal": "S",
            "mode": "context",
            "duty_now": {
                "kind": "l1",
                "do": "MANDATORY L1 " + ("do " * 80),
                "draft": {"how": [SP.OPEN_TAILS_HOW], "prev_letter": letter,
                          "instruction": "full instruction " + ("y" * 80)},
            },
            "summary_due": {
                "l1": "due",
                "l1_pending": 20,
                "l1_package": fat_pkg,
                "l1_source_event_ids": ",".join("remember_%d" % i for i in range(40)),
            },
            "letter_from_past": letter,
            "facts": [{"fact": "z" * 3000} for _ in range(8)],
            "window_map": [{"text": "w" * 2000} for _ in range(5)],
        }
        raw = C._dumps(obj, limit=C.RESP_LIMIT)
        parsed = json.loads(raw)
        self.assertIn("letter_from_past", parsed)
        self.assertEqual(parsed["letter_from_past"]["points"][0]["text"], letter["points"][0]["text"])
        self.assertNotIn("…(trimmed)", json.dumps(parsed["letter_from_past"], ensure_ascii=False))
        draft = (parsed.get("duty_now") or {}).get("draft") or {}
        if "prev_letter" in draft:
            self.assertEqual(draft["prev_letter"]["points"][0]["text"], letter["points"][0]["text"])
        self.assertTrue(parsed.get("_trimmed") or len(raw) <= C.RESP_LIMIT + 4000)

    def test_dumps_turn_keeps_realistic_payload_whole(self):
        """Turn path must not set _trimmed or cut seal, letter, inbox, duties, or hits."""
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp"))
        import common as C
        seal = "🔐 SKV | #3184·b6b2 | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]"
        letter = {
            "from_l1": "s-live",
            "points": [{"text": "unfinished promise stays whole", "status": "open", "carry": 0}],
            "created_turn": 1,
        }
        turn_text = "[grok-bot] Q: Это " + ("полный ход агента " * 40)
        duty_do = "MANDATORY L1 write every stage " + ("done " * 80)
        obj = {
            "seal": seal,
            "mode": "context",
            "saved": False,
            "duty_now": {
                "kind": "l1",
                "do": duty_do,
                "draft": {"how": [SP.OPEN_TAILS_HOW], "prev_letter": letter},
            },
            "summary_due": {
                "l1": "due",
                "l1_package": {"turns": [{"agent_id": "grok-bot", "text": turn_text}]},
            },
            "letter_from_past": letter,
            "inbox": ["m_abc12345! grok-bot->gemini count the letters and reply in full"],
            "inbox_sent": {"op": "inbox_to", "to": "gemini", "msg_id": "m_abc12345", "status": "open"},
            "facts": [{"ev": "remember_%d" % i, "fact": "memory hit " + ("kept " * 80)} for i in range(12)],
            "project_map_text": {"id": "MAP", "text": "map " + ("node " * 400)},
        }
        raw = C._dumps_turn(obj)
        parsed = json.loads(raw)
        self.assertNotIn("_trimmed", parsed)
        self.assertNotIn("_dropped_keys", parsed)
        self.assertGreater(len(raw), C.RESP_LIMIT)
        self.assertEqual(parsed["seal"], seal)
        self.assertNotIn("…", parsed["seal"])
        self.assertEqual(parsed["letter_from_past"]["points"][0]["text"], letter["points"][0]["text"])
        self.assertEqual(parsed["inbox"], obj["inbox"])
        self.assertEqual(parsed["inbox_sent"]["msg_id"], "m_abc12345")
        self.assertEqual(parsed["duty_now"]["do"], duty_do)
        self.assertEqual(parsed["summary_due"]["l1_package"]["turns"][0]["text"], turn_text)
        self.assertEqual(parsed["summary_due"]["l1_package"]["turns"][0]["agent_id"], "grok-bot")
        self.assertEqual(parsed["facts"][0]["fact"], obj["facts"][0]["fact"])
        self.assertEqual(parsed["project_map_text"]["text"], obj["project_map_text"]["text"])


class LetterAlias(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()
        self.uid = "u_alias"

    def tearDown(self):
        shelves.BASE_DIR = self._orig
        shelves._ready.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_alias_cannot_authenticate_and_letter_stays_on_its_chain(self):
        import sqlite3
        from app.room.identity import find_by_token, token_hash
        from app.room.schema import ensure
        token = "unit_test_token_NOT_a_name"
        ac = sqlite3.connect(":memory:")
        try:
            ensure(ac)
            ac.execute(
                "INSERT INTO agents (id, key_id, chain_id, name, display_name, role, token_hash, created_at, last_seen_at) "
                "VALUES ('lined','k-old','ch_line','lined','lined','assistant',?, '2026-12-01','2026-12-01')",
                (token_hash("line-token"),),
            )
            ac.commit()
            self.assertIsNone(find_by_token(ac, "k-old", "ch_other", token_hash("line-token")))
            self.assertIsNone(find_by_token(ac, "k-public", "ch_api", hashlib.sha256(token.encode()).hexdigest()))
        finally:
            ac.close()
        L.save(self.uid, actor="grok-bot", chain="ch_api", l1_sid="s-live", letter=["whole point"], turn_no=1)
        other = {}
        L.attach(other, self.uid, actor="grok-bot", chain="ch_other", turn_no=2, is_step1=True)
        self.assertNotIn("letter_from_past", other)
        same = {}
        L.attach(same, self.uid, actor="grok-bot", chain="ch_api", turn_no=2, is_step1=True)
        self.assertEqual(same["letter_from_past"]["points"][0]["text"], "whole point")

    def test_l1_turn_text_is_whole_and_lookup_keeps_the_stored_name(self):
        import sqlite3
        body = "Q: Это " + ("длинный ход " * 80)
        text = SP.format_l1_turn_text(body, "grok-bot")
        self.assertGreater(len(text), SP.L1_TURN_TEXT_CLIP)
        self.assertNotIn("…", text)
        self.assertTrue(text.startswith("[grok-bot] Q: Это"))
        self.assertIn("длинный ход", text)
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE event_metadata (event_id TEXT, actor_agent_id TEXT)")
            conn.execute(
                "INSERT INTO event_metadata (event_id, actor_agent_id) VALUES ('e1', 'grok-bot')"
            )
            out = SP._lookup_batch_agents(conn, [(1, "e1")])
            self.assertEqual(out.get(1), "grok-bot")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
