"""Railroad amnesia: never trim L1/L2 duty instructions; OPEN_TAILS in how; shown_count before archive."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "mcp"))

from app import board, duty_now as DN, open_tails as ot, shelves, summary_package as SP
import common as mcp_common


class TestDutyInstructionNeverTrimmed(unittest.TestCase):
    def test_shrink_keeps_do_instruction_how(self):
        long_do = "MANDATORY L1 SUMMARY: " + ("stage " * 80)
        long_how = "Nothing forgotten? Compare the conversation with the open board items listed below. " + ("x" * 200)
        payload = {
            "seal": "S",
            "duty_now": {
                "id": "l1",
                "kind": "l1",
                "do": long_do,
                "draft": {
                    "instruction": long_do,
                    "how": [long_how, "Send it with source_event_ids."],
                },
            },
            "facts": [{"fact": "y" * 400}],
        }
        shrunk = mcp_common._shrink(payload, 80)
        self.assertEqual(shrunk["duty_now"]["do"], long_do)
        self.assertEqual(shrunk["duty_now"]["draft"]["instruction"], long_do)
        self.assertEqual(shrunk["duty_now"]["draft"]["how"][0], long_how)
        self.assertNotIn("…(trimmed)", shrunk["duty_now"]["do"])
        self.assertTrue(str(shrunk["facts"][0]["fact"]).endswith("…(trimmed)"))

    def test_dumps_keeps_duty_instruction_whole(self):
        long_do = "MANDATORY L2 SUMMARY: " + ("headline " * 120)
        obj = {
            "seal": "S",
            "duty_now": {
                "do": long_do,
                "draft": {"instruction": long_do, "how": [SP.OPEN_TAILS_HOW]},
            },
            "facts": [{"fact": "z" * 5000}],
            "window_map": [{"text": "w" * 3000}],
        }
        raw = mcp_common._dumps(obj, limit=4000)
        parsed = json.loads(raw)
        self.assertEqual(parsed["duty_now"]["do"], long_do)
        self.assertEqual(parsed["duty_now"]["draft"]["instruction"], long_do)
        self.assertIn(SP.OPEN_TAILS_HOW, parsed["duty_now"]["draft"]["how"])
        self.assertNotIn("…(trimmed)", parsed["duty_now"]["do"])


class TestOpenTailsHowAndBoardList(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()
        self.uid = "u_rail"
        os.environ["SKV_OPEN_TAILS"] = "1"

    def tearDown(self):
        shelves.BASE_DIR = self._orig_base
        shelves._ready.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_how_and_open_board_items_on_l1_and_l2(self):
        board.act(self.uid, item_id="T187", action="add", kind="task", title="Fix last-turn stamp", project="skv")
        pkg = {
            "instruction": SP.l1_instruction(10, "e1,e2"),
            "turns": [],
            "source_event_ids": ["e1", "e2"],
            "open_board_items": SP.compact_open_board_items(self.uid),
        }
        items = DN.collect({"summary_due": {"l1": "due", "l1_package": pkg, "l1_pending": 10}}, {})
        out = DN._render(items[0], {}, 0)
        self.assertIn(SP.OPEN_TAILS_HOW, out["draft"]["how"])
        self.assertTrue(any(b["id"] == "T187" for b in out["draft"]["open_board_items"]))
        self.assertNotIn("ONLY if there is an explicit", out["do"])

        l2_pkg = {"instruction": SP.l2_instruction(10, "l1:1"), "l1_summaries": [], "open_board_items": SP.compact_open_board_items(self.uid)}
        items2 = DN.collect({"summary_due": {"l2": "due", "l2_package": l2_pkg}}, {})
        out2 = DN._render(items2[0], {}, 0)
        self.assertIn(SP.OPEN_TAILS_HOW, out2["draft"]["how"])
        self.assertTrue(any(b["id"] == "T187" for b in out2["draft"]["open_board_items"]))

    def test_tail_may_cite_board_t_id(self):
        board.act(self.uid, item_id="T_RAIL_FIX", action="add", kind="task", title="Railroad amnesia", project="skv")
        tid, act = ot.add_tail(self.uid, "OPEN_TAILS: T_RAIL_FIX drifted after the first pass", project="skv")
        self.assertEqual(act, "added")
        self.assertIn("T_RAIL_FIX", ot._extract_task_ids("OPEN_TAILS: T_RAIL_FIX | leftover"))

    def test_cited_tid_not_dropped_when_title_overlaps(self):
        board.act(self.uid, item_id="T182", action="add", kind="task", title="Telegram outreach", project="skv")
        tid, act = ot.add_tail(self.uid, "T182: Telegram outreach", project="skv")
        self.assertEqual(act, "added")
        self.assertTrue(tid.startswith("tl_"))
        self.assertEqual(ot._extract_task_ids("The Turn True Telegram T182"), ["T182"])


class TestUnseenTailsNotArchived(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig_base = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()
        self.uid = "u_rail2"
        os.environ["SKV_OPEN_TAILS"] = "1"
        self.t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self):
        shelves.BASE_DIR = self._orig_base
        shelves._ready.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_expire_and_l2_archive_skip_shown_count_zero(self):
        tid, _ = ot.add_tail(self.uid, "never shown railroad tail", now=self.t0)
        n = ot.expire_stale(self.uid, now=self.t0 + timedelta(days=8))
        self.assertEqual(n, 0)
        c = ot._conn(self.uid)
        try:
            row = c.execute("SELECT status, shown_count FROM open_tails WHERE id=?", (tid,)).fetchone()
        finally:
            c.close()
        self.assertEqual(row[0], "open")
        self.assertEqual(row[1], 0)

        res = ot.ingest_from_summary(
            self.uid, "L2 period summary with no tails line", is_l1=False, now=self.t0 + timedelta(days=1),
            shown_ids=[tid],
        )
        self.assertNotIn(tid, res.get("archived") or [])

        resp = {"verdict": "pass", "saved": True}
        ot.apply(resp, self.uid, ctx={"message": "что дальше?"}, st={}, turn_no=1, step_one=True, now=self.t0)
        c = ot._conn(self.uid)
        try:
            shown = c.execute("SELECT shown_count FROM open_tails WHERE id=?", (tid,)).fetchone()[0]
        finally:
            c.close()
        self.assertGreaterEqual(int(shown or 0), 1)
        n2 = ot.expire_stale(self.uid, now=self.t0 + timedelta(days=8))
        self.assertGreaterEqual(n2, 1)


if __name__ == "__main__":
    unittest.main()
