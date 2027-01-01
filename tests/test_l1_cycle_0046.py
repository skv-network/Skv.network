"""L1 cycle: raw window on the save, no Stage-1 echo, step-2 tag miss, skip escalation."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from app import ctx_canary as CC
from app import duty_close as DC
from app import duty_now as DN
from app import summary_package as SP
from app.turn_layer import STEP1_SKIPPED, mark_skipped_step1, reset_step1_skip_streak


def _events(path, n, raw_for):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, essence TEXT, raw_dialogue TEXT)"
    )
    conn.execute(
        "CREATE TABLE summary_l1 (session_id TEXT, user_id TEXT, topic TEXT, summary_text TEXT, "
        "message_count INT, created_at TEXT, from_rowid INT, to_rowid INT)"
    )
    for i in range(1, n + 1):
        conn.execute(
            "INSERT INTO event_metadata (event_id, time_str, essence, raw_dialogue) VALUES (?,?,?,?)",
            ("u::ev_%02d" % i, "2026-12-20 10:%02d" % i, "ess %d" % i, raw_for(i)),
        )
    conn.commit()
    return conn


class L1Material(unittest.TestCase):
    def test_settle_does_not_publish_the_stage_echo(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            resp = {"summary_due": {"l1": DC.l1_due_line(2), "l1_pending": 2}, "duties": []}
            DC.settle(resp, {"draft_summary": "Stage echo of this answer.", "recap": []}, path, "u", "s", 1)
            self.assertNotIn("l1_draft", resp)
        finally:
            os.remove(path)

    def test_save_keeps_raw_turns_prev_l1_and_letter(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = _events(path, 12, lambda i: "User: Q%02d raw\nAssistant: A%02d raw" % (i, i))
        try:
            conn.execute(
                "INSERT INTO summary_l1 (session_id, topic, summary_text, created_at, from_rowid, to_rowid) "
                "VALUES (?,?,?,?,?,?)",
                ("s0", "prior", "Previous L1 said the port stays 8000.", "2026-12-19", 1, 2),
            )
            conn.commit()
            pkg = SP.build_l1_package(conn, user_id="u-l1")
            pkg["prev_letter"] = {"points": [{"text": "LETTER_KEEP", "status": "open"}]}
            due = {
                "l1": "L1 fresh",
                "l1_pending": pkg["pending_total"],
                "l1_source_event_ids": ",".join(pkg["source_event_ids"]),
                "l1_package": pkg,
            }
            state = {"miss": {}, "turn": 1, "urgent_turn": 0, "l1_backlog_at": 1}
            out = DN.apply(
                {"saved": True, "seal": "#1", "summary_due": due, "l1_draft": "Stage 1: not the window"},
                {"state": state, "second_turn": True, "message": "save"},
            )
            self.assertNotIn("l1_draft", out)
            self.assertNotIn("duty_now", out)
            mat = out.get("l1_material") or {}
            self.assertIn("Q03 raw", mat["turns"][0]["text"])
            self.assertIn("port stays 8000", str(mat.get("prev_l1")))
            self.assertEqual(mat["letter"]["points"][0]["text"], "LETTER_KEEP")
        finally:
            conn.close()
            os.remove(path)

    def test_debt_material_follows_the_five_turn_slot(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = _events(path, 20, lambda i: "User: Q%02d whole\nAssistant: A%02d whole" % (i, i))
        try:
            pkg = SP.build_l1_package(conn, user_id="u-l1")
            due = {
                "l1": "L1 backlog",
                "l1_pending": pkg["pending_total"],
                "l1_source_event_ids": ",".join(pkg["source_event_ids"]),
                "l1_package": pkg,
            }
            state = {"miss": {}, "turn": 0, "urgent_turn": 0}
            seen = []
            for n in range(1, 7):
                out = DN.apply(
                    {"saved": True, "seal": "#1", "summary_due": __import__("json").loads(__import__("json").dumps(due))},
                    {"state": state, "message": "tick %d" % n},
                )
                mat = out.get("l1_material") or {}
                seen.append(bool(mat.get("turns")))
                if mat.get("turns"):
                    self.assertIn("Q01 whole", mat["turns"][0]["text"])
            self.assertEqual(seen, [True, False, False, False, False, True])
            held = DN.apply(
                {"saved": True, "seal": "#1", "summary_due": __import__("json").loads(__import__("json").dumps(due))},
                {"state": state, "second_turn": True, "message": "same slot"},
            )
            self.assertTrue((held.get("l1_material") or {}).get("turns"))
        finally:
            conn.close()
            os.remove(path)


class SkipAndTag(unittest.TestCase):
    def test_warned_skip_asks_for_a_pack(self):
        reset_step1_skip_streak("unit", "esc")
        for _ in range(2):
            row = {"saved": True, "seal": "#1"}
            mark_skipped_step1(row, had_first=False, has_draft=True, agent="unit", session="esc")
            self.assertNotIn("step1_recovery", row)
        third = {"saved": True, "seal": "#3"}
        mark_skipped_step1(third, had_first=False, has_draft=True, agent="unit", session="esc")
        self.assertEqual(third["step1_skipped"], STEP1_SKIPPED)
        self.assertEqual(third["step1_recovery"], "light")
        self.assertTrue(third["_no_step1"])
        for n in range(4, 6):
            row = {"saved": True, "seal": "#%d" % n}
            mark_skipped_step1(row, had_first=False, has_draft=True, agent="unit", session="esc")
            self.assertEqual(row["step1_recovery"], "light")
        sixth = {"saved": True, "seal": "#6"}
        mark_skipped_step1(sixth, had_first=False, has_draft=True, agent="unit", session="esc")
        self.assertEqual(sixth["step1_recovery"], "full")

    def test_straight_save_counts_a_missing_tag(self):
        tmp = tempfile.mkdtemp()
        import app.shelves as shelves
        old = shelves.BASE_DIR
        shelves.BASE_DIR = tmp
        shelves._ready.clear()
        os.environ.pop("SKV_CTX_CANARY", None)
        try:
            shelves.connect("u-canary").close()
            CC.issue("u-canary", "agent", "sess")
            first = {"saved": True, "seal": "#1", "_no_step1": True}
            out, detected, light = CC.note_straight_save(first, "u-canary", "agent", "sess", "")
            self.assertTrue(light)
            self.assertTrue(detected)
            self.assertNotIn("_no_step1", out)
            shown = CC.finish(out, "u-canary", "agent", "sess", step1=False, detected=detected, light=light)
            self.assertEqual(shown.get("recovery"), "light")
            self.assertIn("turns", shown.get("recovery_pack") or {})
            second = {"saved": True, "seal": "#2", "_no_step1": True}
            out2, det2, light2 = CC.note_straight_save(second, "u-canary", "agent", "sess", "")
            self.assertTrue(det2)
            self.assertFalse(light2)
            self.assertTrue(out2.get("step_one"))
            matched = {"saved": True, "_no_step1": True}
            tag = CC.issue("u-canary", "agent", "sess")
            out3, det3, light3 = CC.note_straight_save(matched, "u-canary", "agent", "sess", tag)
            self.assertFalse(det3)
            self.assertFalse(light3)
            self.assertNotIn("step_one", out3)
        finally:
            shelves.BASE_DIR = old
            shelves._ready.clear()


if __name__ == "__main__":
    unittest.main()
