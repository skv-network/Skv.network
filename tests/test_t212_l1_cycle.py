"""T212: debt L1 carries the oldest raw batch every 5 turns; a fresh window is not held; a letter returns on the next compression."""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest

from app import duty_now as DN
from app import l1_letter as LL
from app import shelves
from app import summary_package as SP
from app.turn_pack import core as TPC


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


class DebtAndFresh(unittest.TestCase):
    def test_debt_duty_has_raw_text_every_five_then_holds(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = _events(path, 20, lambda i: "User: Q%02d whole\nAssistant: A%02d whole" % (i, i))
        try:
            pkg = SP.build_l1_package(conn, user_id="u-t212")
            self.assertTrue(pkg["backlog"])
            self.assertGreaterEqual(len(pkg["turns"]), 10)
            self.assertIn("Q01 whole", pkg["turns"][0]["text"])
            due = {
                "l1": "L1 backlog",
                "l1_pending": pkg["pending_total"],
                "l1_source_event_ids": ",".join(pkg["source_event_ids"]),
                "l1_package": pkg,
            }
            state = {"miss": {}, "turn": 0, "urgent_turn": 0}
            ids = []
            for n in range(1, 7):
                out = DN.apply(
                    {"saved": True, "seal": "#1", "summary_due": __import__("json").loads(__import__("json").dumps(due))},
                    {"state": state, "message": "tick %d" % n},
                )
                duty = out.get("duty_now") or {}
                ids.append(duty.get("id"))
                if duty.get("id") == "l1_overdue":
                    self.assertNotIn("turns", duty.get("draft") or {})
                    turns = (out.get("l1_material") or {}).get("turns") or []
                    self.assertTrue(turns)
                    self.assertIn("Q01 whole", turns[0]["text"])
                    self.assertIn("A01 whole", turns[0].get("answer") or turns[0]["text"])
                else:
                    self.assertNotIn("duty_now", out)
            self.assertEqual(ids, ["l1_overdue", None, None, None, None, "l1_overdue"])
        finally:
            conn.close()
            os.remove(path)

    def test_fresh_window_keeps_prev_l1_and_is_not_held(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = _events(path, 17, lambda i: "User: F%02d\nAssistant: G%02d" % (i, i))
        try:
            conn.execute(
                "INSERT INTO summary_l1 (session_id, topic, summary_text, created_at, from_rowid, to_rowid) "
                "VALUES (?,?,?,?,?,?)",
                ("s0", "prior", "Previous L1 said the port stays 8000.", "2026-12-19", 1, 5),
            )
            conn.commit()
            pkg = SP.build_l1_package(conn, user_id="u-t212")
            self.assertIsNotNone(pkg)
            self.assertFalse(pkg["backlog"])
            self.assertGreaterEqual(pkg["count"], 10)
            self.assertLessEqual(pkg["count"], 15)
            self.assertIn("port stays 8000", (pkg.get("prev_l1") or {}).get("text") or "")
            due = {
                "l1": "L1 fresh",
                "l1_pending": pkg["pending_total"],
                "l1_source_event_ids": ",".join(pkg["source_event_ids"]),
                "l1_package": pkg,
            }
            state = {"miss": {}, "turn": 0, "urgent_turn": 0, "l1_backlog_at": 1}
            for n in range(2):
                out = DN.apply(
                    {"saved": True, "seal": "#1", "summary_due": __import__("json").loads(__import__("json").dumps(due))},
                    {"state": state, "message": "fresh %d" % n},
                )
                duty = out.get("duty_now") or {}
                self.assertEqual(duty.get("kind"), "l1")
                self.assertNotEqual(duty.get("id"), "l1_overdue")
                self.assertNotIn("prev_l1", duty.get("draft") or {})
                self.assertIn("port stays 8000", str((out.get("l1_material") or {}).get("prev_l1")))
        finally:
            conn.close()
            os.remove(path)

    def test_overdue_duty_with_turns_is_not_deduped_away(self):
        duty = {
            "id": "l1_overdue",
            "kind": "summary",
            "do": "write it",
            "turns": [{"event_id": "ev_01", "text": "User: Q01\nAssistant: A01"}],
            "source_event_ids": "ev_01",
        }
        duties_out, _c, _s, sd_out = TPC.shape_duties(
            duties=[duty, "other"],
            summary_due={"l1": "due", "l1_pending": 20, "l1_package": {"turns": duty["turns"]}},
        )
        self.assertTrue(any(isinstance(d, dict) and d.get("id") == "l1_overdue" and d.get("turns") for d in duties_out))
        self.assertIn("l1_package", sd_out)
        copied = dict(sd_out)
        copied["id"] = "l1_overdue"
        duties_out2, _c2, _s2, _sd2 = TPC.shape_duties(duties=[copied], summary_due=dict(sd_out))
        self.assertNotIn("l1_package", __import__("json").dumps(duties_out2))


class LetterComesBack(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = shelves.BASE_DIR
        shelves.BASE_DIR = self.tmp
        shelves._ready.clear()
        self.uid = "u_t212_letter"

    def tearDown(self):
        shelves.BASE_DIR = self._orig
        shelves._ready.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_letter_returns_on_the_next_reset_once(self):
        LL.save(self.uid, actor="grok-build", chain="ch1", l1_sid="s1", letter=["unfinished X"], turn_no=10)
        first = {}
        LL.attach(first, self.uid, actor="grok-build", chain="ch1", turn_no=11, is_step1=True)
        self.assertIn("letter_from_past", first)
        ordinary = {}
        LL.attach(ordinary, self.uid, actor="grok-build", chain="ch1", turn_no=12, is_step1=True, on_reset=False)
        self.assertNotIn("letter_from_past", ordinary)
        reset = {}
        LL.attach(reset, self.uid, actor="grok-build", chain="ch1", turn_no=13, is_step1=True, on_reset=True)
        self.assertEqual(reset["letter_from_past"]["points"][0]["text"], "unfinished X")
        again = {}
        LL.attach(again, self.uid, actor="grok-build", chain="ch1", turn_no=14, is_step1=True, on_reset=True)
        self.assertNotIn("letter_from_past", again)


if __name__ == "__main__":
    unittest.main()
