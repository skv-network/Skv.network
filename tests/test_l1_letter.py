"""Letter to future self: store with L1, show twice, include in next package, never trim."""
from __future__ import annotations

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


if __name__ == "__main__":
    unittest.main()
