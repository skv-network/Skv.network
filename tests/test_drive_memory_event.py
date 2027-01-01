"""Drive puts land on the memory line as a description and a link. File bytes stay on Drive."""
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))

from app import drive_files as df


class TestDriveMemoryEvent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = df.META_BASE
        df.META_BASE = self.tmp
        self.mem = df.MemoryDrive()
        self.tokens = df.MemTokens()
        df.connect_token("u@test.com", "line_a", "Line A", json.dumps({"access_token": "tok"}), self.tokens, self.mem)

    def tearDown(self):
        df.META_BASE = self._old
        df.CALL_CHAIN.set(None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_put_writes_description_and_link_not_bytes(self):
        marker = b"BYTESMARKER_SHOULD_NOT_BE_IN_EVENT"
        body = b"alpha uniquechunktoken beta\n" + marker
        saved = df.place(
            "u@test.com", "line_a", "Line A", body, "notes.txt", "quarterly lantern label",
            mime="text/plain", client=self.mem, force_drive=True,
        )
        self.assertTrue(saved["ok"])
        self.assertTrue(saved["stored_in_db"])
        self.assertIn("https://drive.google.com", saved["web_link"])
        conn = df._open("u@test.com")[0]
        try:
            row = conn.execute(
                "SELECT raw_dialogue, source FROM event_metadata WHERE event_id=?",
                (saved["event_id"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertIn("quarterly lantern label", row[0])
        self.assertIn(saved["web_link"], row[0])
        self.assertNotIn("BYTESMARKER_SHOULD_NOT_BE_IN_EVENT", row[0])
        self.assertNotIn(marker.decode(), row[0])
        self.assertEqual(row[1], "drive")

        df.CALL_CHAIN.set(("u@test.com", "line_a"))
        from app.search_text import _drive_hits
        hits = _drive_hits("u@test.com", "uniquechunktoken", limit=3)
        self.assertTrue(hits)
        self.assertIn("uniquechunktoken", hits[0]["summary"])
        self.assertEqual(hits[0]["source"], "drive")

        from app.search_pack import _attach_drive
        normal = {"event_id": "u@test.com::plain", "score": 9.0, "summary": "ordinary memory", "source": "personal"}
        merged = _attach_drive("u@test.com", "uniquechunktoken", [normal])
        self.assertEqual(merged[0]["event_id"], normal["event_id"])
        self.assertEqual(merged[1]["source"], "drive")
        self.assertLess(float(merged[1]["score"]), float(normal["score"]))

    def test_backfill_fills_a_missing_event(self):
        saved = df.place(
            "u@test.com", "line_a", "Line A", b"beta lantern body", "plan.md", "scaling plan label",
            mime="text/plain", client=self.mem, force_drive=True,
        )
        conn = df._open("u@test.com")[0]
        try:
            conn.execute("DELETE FROM event_metadata WHERE event_id=?", (saved["event_id"],))
            conn.commit()
        finally:
            conn.close()
        out = df.backfill_memory_events("u@test.com")
        self.assertGreaterEqual(out["wrote"], 1)
        conn = df._open("u@test.com")[0]
        try:
            raw = conn.execute(
                "SELECT raw_dialogue FROM event_metadata WHERE event_id=?",
                (saved["event_id"],),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertIn("scaling plan label", raw)
        self.assertIn(saved["web_link"], raw)

    def test_deep_thread_keeps_the_drive_line(self):
        from app.recall_later.queue import call_with_drive_chain, drive_chain_from_request

        df.CALL_CHAIN.set(("u@test.com", "line_a"))
        pair = drive_chain_from_request()
        df.CALL_CHAIN.set(None)
        seen = {}

        def _look():
            seen["pair"] = df.CALL_CHAIN.get()

        call_with_drive_chain(pair, _look)
        self.assertEqual(seen["pair"], ("u@test.com", "line_a"))
        self.assertIsNone(df.CALL_CHAIN.get())

    def test_assembler_puts_drive_chunk_behind_a_normal_hit(self):
        import app.context_assembler as ca
        import app.memory_v2 as mv
        import app.recall_polish as rp

        body = b"alpha uniquechunktoken beta\n"
        saved = df.place(
            "u@test.com", "line_a", "Line A", body, "notes.txt", "quarterly lantern label",
            mime="text/plain", client=self.mem, force_drive=True,
        )
        self.assertTrue(saved["stored_in_db"])
        conn = df._open("u@test.com")[0]
        try:
            conn.execute(
                """INSERT INTO event_metadata
                   (event_id, time_str, essence, raw_dialogue, messages_count, links_json, topics_json, status, kind, source, gist)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                ("u@test.com::plain", "2027-01-02 00:00", "ordinary", "ordinary memory about tires",
                 1, "[]", "[]", "active", "note", "personal", "ordinary"),
            )
            conn.commit()
        finally:
            conn.close()
        old_rank = ca.rank
        old_base = (mv.BASE_DIR, rp.BASE)
        mv.BASE_DIR = self.tmp
        rp.BASE = self.tmp

        def _rank(uid, user_message, search_as="", recent_turns=None):
            return [("u@test.com::plain", 4.0)], {"short": False}

        ca.rank = _rank
        df.CALL_CHAIN.set(("u@test.com", "line_a"))
        try:
            rows, _info = ca.retrieve("u@test.com", "uniquechunktoken", keep=5)
        finally:
            ca.rank = old_rank
            mv.BASE_DIR = old_base[0]
            rp.BASE = old_base[1]
            df.CALL_CHAIN.set(None)
        self.assertGreaterEqual(len(rows), 2)
        self.assertEqual(rows[0]["event_id"], "u@test.com::plain")
        self.assertIn("uniquechunktoken", rows[1]["summary"])
        self.assertNotIn("uniquechunktoken", rows[0]["summary"])
