"""L2 duty keeps L1 text after the package cache, and does not gate without that text."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from app import duty_now as DN
from app import summary_package as SP
from app.turn_pack import core as TPC


class L2Material(unittest.TestCase):
    def test_package_includes_l1_text_and_previous_l2(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, essence TEXT, raw_dialogue TEXT)"
            )
            conn.execute(
                "CREATE TABLE summary_l1 (session_id TEXT, topic TEXT, summary_text TEXT, created_at TEXT, "
                "from_rowid INT, to_rowid INT)"
            )
            conn.execute(
                "CREATE TABLE summary_l2_blocks (id INTEGER PRIMARY KEY, source TEXT, period_key TEXT, "
                "from_rowid INT, to_rowid INT, text TEXT, chain_id TEXT)"
            )
            for i in range(3, 15):
                conn.execute(
                    "INSERT INTO summary_l1 (session_id, topic, summary_text, created_at, from_rowid, to_rowid) "
                    "VALUES (?,?,?,?,?,?)",
                    ("s", "t", "L1 text %d stays whole" % i, "2026-12-21", i, i),
                )
            conn.execute(
                "INSERT INTO summary_l2_blocks (source, period_key, from_rowid, to_rowid, text) "
                "VALUES ('agent','p0',1,2,'Previous L2 said the port stays 8000.')"
            )
            conn.commit()
            pkg = SP.build_l2_package(conn)
            self.assertIsNotNone(pkg)
            self.assertGreaterEqual(len(pkg["l1_summaries"]), 10)
            self.assertIn("L1 text 3 stays whole", pkg["l1_summaries"][0]["text"])
            self.assertIn("port stays 8000", pkg["prev_l2"]["text"])
            self.assertIn("not an event id", pkg["instruction"])
        finally:
            conn.close()
            os.remove(path)

    def test_cached_turn_keeps_rows_for_the_duty(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            pkg = {
                "source_l1_ids": ["l1:1", "l1:2"],
                "l1_summaries": [{"id": "l1:1", "text": "alpha whole"}, {"id": "l1:2", "text": "beta whole"}],
                "prev_l2": {"id": "l2:9", "text": "earlier period"},
                "instruction": "read the summaries",
            }
            due = {"l2": "L2 due", "l2_pending": 12, "l2_source_l1_ids": "l1:1,l1:2", "l2_package": pkg}
            r1 = {"seal": "SKV #1", "duties": [], "summary_due": dict(due)}
            TPC.finish(r1, {"db": path, "user": "u1", "session": "s1", "message": "hi", "compressed": True})
            self.assertIn("l2_package", r1.get("summary_due") or {})
            r2 = {"seal": "SKV #2", "duties": [], "summary_due": {"l2": "L2 due", "l2_pending": 12, "l2_source_l1_ids": "l1:1,l1:2", "l2_package": dict(pkg)}}
            TPC.finish(r2, {"db": path, "user": "u1", "session": "s1", "message": "next", "recap": "done"})
            sd = r2.get("summary_due") or {}
            self.assertTrue(sd.get("l2_package_cached"))
            self.assertNotIn("l2_package", sd)
            self.assertEqual(sd.get("l2_rows")[0]["text"], "alpha whole")
            self.assertEqual(sd.get("prev_l2")["text"], "earlier period")
            out = DN.apply(
                {"saved": True, "seal": "#2", "mode": "context", "summary_due": sd, "memory": {"hits": [{"id": "e1"}]}},
                {"state": {"miss": {"l2": 4}, "turn": 3, "urgent_turn": 0}, "message": "next", "user": "u1", "session": "s1"},
            )
            draft = (out.get("duty_now") or {}).get("draft") or {}
            self.assertNotIn("l1_summaries", draft)
            self.assertNotIn("prev_l2", draft)
            mat = out.get("l2_material") or {}
            self.assertEqual(mat["l1_summaries"][0]["text"], "alpha whole")
            self.assertEqual(mat["prev_l2"]["text"], "earlier period")
        finally:
            os.remove(path)

    def test_ids_only_l2_does_not_gate_context(self):
        out = DN.apply(
            {
                "saved": True,
                "seal": "#3",
                "mode": "context",
                "summary_due": {"l2": "L2 due", "l2_pending": 12, "l2_source_l1_ids": "l1:1227,l1:1257"},
                "memory": {"hits": [{"id": "e1"}]},
                "facts": ["a fact"],
            },
            {"state": {"miss": {"l2": 4}, "turn": 5, "urgent_turn": 0}, "message": "go", "user": "u1", "session": "s1"},
        )
        self.assertNotEqual(out.get("context_gate"), "GATED")
        self.assertEqual((out.get("memory") or {}).get("hits"), [{"id": "e1"}])
        self.assertNotIn("l1_summaries", (out.get("duty_now") or {}).get("draft") or {})
