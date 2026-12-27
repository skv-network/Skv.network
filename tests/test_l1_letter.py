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
        shelves.BASE_DIR = self._orig
        shelves._ready.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_caps_five_short_points(self):
        pts, close = L.parse_letter(["a", "b", "c", "d", "e", "f"])
        self.assertEqual(pts, ["a", "b", "c", "d", "e"])
        pts, close = L.parse_letter({"close": ["done", "carried"], "points": ["next focus"]})
        self.assertEqual(pts, ["next focus"])
        self.assertEqual(close, ["done", "carried"])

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
        L.attach(r3, self.uid, actor="grok-build", chain="ch1", turn_no=16, is_step1=True)
        self.assertIn("letter_from_past", r3)
        r4 = {}
        L.attach(r4, self.uid, actor="grok-build", chain="ch1", turn_no=20, is_step1=True)
        self.assertNotIn("letter_from_past", r4)
        r_s2 = {}
        L.attach(r_s2, self.uid, actor="grok-build", chain="ch1", turn_no=11, is_step1=False)
        self.assertNotIn("letter_from_past", r_s2)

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
        self.assertEqual(out["draft"]["prev_letter"]["points"][0]["text"], "focus next")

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
        self.assertEqual(row[0], "grok-bot")
        self.assertEqual(row[1], 42)
        r_name, r_tok = {}, {}
        L.attach(r_name, self.uid, actor="grok-bot", chain="ch_bot", turn_no=43, is_step1=True)
        self.assertIn("letter_from_past", r_name)
        # shown_first is now set; a second attach on the same turn must not be required
        # for the first-show. Fresh row for token-path:
        L.save(self.uid, actor=token, chain="ch_other", l1_sid="s-bot2",
               letter=["risk next"], turn_no=50)
        L.attach(r_tok, self.uid, actor=token, chain="ch_api", turn_no=51, is_step1=True)
        self.assertIn("letter_from_past", r_tok)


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


if __name__ == "__main__":
    unittest.main()
