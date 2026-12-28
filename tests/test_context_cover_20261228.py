"""Batch 2: context hits show the parent summary, forced search stays clipped."""
import copy
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from app import duty_now
from app import memory_merge
from app import search_pack
from app.cube_suggest import filter_turn_cubes
from app.search_v2 import _snippet
from app.server_time import format_event_time
from app.summary_package import _event_time


def _db(path):
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE event_metadata (event_id TEXT, time_str TEXT, raw_dialogue TEXT)"
    )
    conn.execute(
        "CREATE TABLE summary_l1 (session_id TEXT, topic TEXT, summary_text TEXT, "
        "from_rowid INTEGER, to_rowid INTEGER)"
    )
    conn.execute(
        "CREATE TABLE summary_l2_blocks (id TEXT, text TEXT, from_rowid INTEGER, "
        "to_rowid INTEGER, source TEXT)"
    )
    return conn


def _event(conn, eid, raw):
    conn.execute(
        "INSERT INTO event_metadata (event_id, time_str, raw_dialogue) VALUES (?,?,?)",
        (eid, "2026-12-27 21:25:00", raw),
    )
    return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


class ContextCoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "mem.db")
        self._orig = search_pack.db_path
        search_pack.db_path = lambda uid: self.path

    def tearDown(self):
        search_pack.db_path = self._orig
        self.tmp.cleanup()

    def test_same_parent_collapses_to_full_l1_and_raw_citation(self):
        conn = _db(self.path)
        full = "PARENTMARK " + ("zeta " * 80) + "ENDMARK"
        r1 = _event(conn, "ch::ev_a", "raw a about tires")
        r2 = _event(conn, "ch::ev_b", "raw b about tires")
        conn.execute(
            "INSERT INTO summary_l1 (session_id, topic, summary_text, from_rowid, to_rowid) "
            "VALUES ('s1','tires',?,?,?)",
            (full, r1, r2),
        )
        conn.commit()
        conn.close()
        hits = [
            {"event_id": "ch::ev_b", "score": 0.2, "summary": "clipped centre …"},
            {"event_id": "ch::ev_a", "score": 0.9, "summary": "other centre …"},
        ]
        out = search_pack.present_context_hits("u", hits, query="tires")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["event_id"], "ch::ev_b")
        self.assertEqual(out[0]["score"], 0.2)
        self.assertIn("ENDMARK", out[0]["summary"])
        self.assertIn("PARENTMARK", out[0]["summary"])
        self.assertNotIn("[cut]", out[0]["summary"])
        self.assertNotIn("…", out[0]["summary"])
        self.assertNotIn("...", out[0]["summary"])

    def test_no_parent_is_three_sentences_around_the_center(self):
        raw = (
            "Alpha one stays here. "
            "Beta two is quiet. "
            "The proxy token lives in this center sentence. "
            "Gamma four follows the center. "
            "Delta five is the tail."
        )
        conn = _db(self.path)
        _event(conn, "ch::ev_raw", raw)
        conn.commit()
        conn.close()
        out = search_pack.present_context_hits(
            "u",
            [{"event_id": "ch::ev_raw", "score": 1, "summary": "short centre …"}],
            query="proxy token lives",
        )
        text = out[0]["summary"]
        self.assertEqual(out[0]["event_id"], "ch::ev_raw")
        self.assertIn("Beta two is quiet.", text)
        self.assertIn("proxy token lives", text)
        self.assertIn("Gamma four follows the center.", text)
        self.assertNotIn("Alpha one", text)
        self.assertNotIn("Delta five", text)
        self.assertNotIn("[cut]", text)
        self.assertNotIn("…", text)
        self.assertEqual(
            search_pack.sentence_window(raw, "alpha"),
            "Alpha one stays here. Beta two is quiet.",
        )
        self.assertEqual(
            search_pack.sentence_window(raw, "delta"),
            "Gamma four follows the center. Delta five is the tail.",
        )
        self.assertEqual(
            search_pack.sentence_window("Only one. Only two.", ""),
            "Only one. Only two.",
        )

    def test_l2_when_no_l1_and_cap_ten_parents(self):
        conn = _db(self.path)
        rid = _event(conn, "ch::ev_l2", "raw without a parent summary here.")
        l2 = "L2WHOLE " + ("omega " * 40) + "L2END"
        conn.execute(
            "INSERT INTO summary_l2_blocks (id, text, from_rowid, to_rowid, source) "
            "VALUES ('b1',?,?,?,'agent')",
            (l2, rid, rid),
        )
        hits = []
        for i in range(11):
            eid = "ch::ev_%02d" % i
            row = _event(conn, eid, "plain raw %d." % i)
            conn.execute(
                "INSERT INTO summary_l1 (session_id, topic, summary_text, from_rowid, to_rowid) "
                "VALUES (?,?,?,?,?)",
                ("s%02d" % i, "t", "SUM%02d END%02d" % (i, i), row, row),
            )
            hits.append({"event_id": eid, "score": 1 - i / 100.0, "summary": "c"})
        conn.commit()
        conn.close()
        parent = search_pack.present_context_hits(
            "u", [{"event_id": "ch::ev_l2", "score": 1, "summary": "c"}], query="raw"
        )
        self.assertIn("L2END", parent[0]["summary"])
        self.assertNotIn("…", parent[0]["summary"])
        capped = search_pack.present_context_hits("u", hits, query="plain")
        self.assertEqual(len(capped), 10)
        blob = " ".join(h["summary"] for h in capped)
        self.assertIn("END00", blob)
        self.assertNotIn("END10", blob)
        self.assertEqual(capped[0]["event_id"], "ch::ev_00")

    def test_forced_search_still_clips(self):
        conn = _db(self.path)
        full = "PARENTMARK " + ("zeta " * 400) + "ENDMARK"
        rid = _event(conn, "ch::ev_a", "centre text about tires and the road.")
        conn.execute(
            "INSERT INTO summary_l1 (session_id, topic, summary_text, from_rowid, to_rowid) "
            "VALUES ('s1','tires',?,?,?)",
            (full, rid, rid),
        )
        conn.commit()
        conn.close()
        packed = search_pack.package("u", [{"event_id": "ch::ev_a", "score": 0.5, "source": "search"}], "tires")
        l1 = packed["hits"][0]["l1"]
        self.assertIn("…", l1)
        self.assertNotIn("ENDMARK", l1)
        snip = _snippet("alpha " * 200, "alpha")
        self.assertTrue(snip.endswith("…"))
        self.assertLess(len(snip), 400)

    def test_seal_badge_only_with_the_open_packet(self):
        ids = ["e%d" % i for i in range(12)]
        pkg = {
            "backlog": True,
            "source_event_ids": ids,
            "instruction": "MANDATORY L1 SUMMARY",
            "turns": [],
        }
        due = {
            "l1": "write",
            "l1_pending": 24,
            "l1_source_event_ids": ",".join(ids),
            "l1_package": pkg,
        }
        base = {
            "saved": True,
            "verdict": "pass",
            "mode": "context",
            "seal": "🔐 SKV | #9 | [READ ✓] [L1 ✗] [L2 ✗] [CLEAN ✗]",
            "guidance": {
                "mandatory": [
                    "[L1 ✗] L1 summary overdue (4 turns): l1_summary=x",
                    "[L2 ✗] L2 summary overdue (6 turns): l2_summary=y",
                    "[CLEAN ✗] housekeeping overdue (3 turns): note the board",
                ],
                "optional": [],
            },
            "next_step": "close duty l1: l1_summary=x",
            "summary_due": due,
            "duties": [],
        }
        quiet = duty_now.apply(
            copy.deepcopy(base),
            {"state": {"miss": {"l1": 3}, "turn": 4, "l1_backlog_at": 4}, "user": "u", "session": "s", "message": "status"},
        )
        self.assertNotIn("duty_now", quiet)
        self.assertNotIn("[L1 ✗]", quiet["seal"])
        self.assertNotIn("[L2 ✗]", quiet["seal"])
        self.assertIn("[CLEAN ✗]", quiet["seal"])
        mand = " ".join(quiet["guidance"]["mandatory"])
        self.assertNotIn("[L1 ✗]", mand)
        self.assertNotIn("[L2 ✗]", mand)
        self.assertIn("[CLEAN ✗]", mand)
        self.assertEqual(quiet["next_step"], "answer")

        shown = duty_now.apply(
            copy.deepcopy(base),
            {"state": {"miss": {}, "turn": 0}, "user": "u", "session": "s", "message": "status"},
        )
        self.assertEqual(shown["duty_now"]["kind"], "l1")
        self.assertIn("[L1 ✗]", shown["seal"])
        self.assertNotIn("[L2 ✗]", shown["seal"])
        self.assertIn("[CLEAN ✗]", shown["seal"])

        tok = duty_now.set_request(l2_summary="Stage map of the ten blocks, written in full and checked.")
        try:
            closed = duty_now.apply(
                {
                    "saved": True,
                    "verdict": "pass",
                    "mode": "context",
                    "_summary_posted": True,
                    "seal": "🔐 SKV | #10 | [READ ✓] [L2 ✗]",
                    "guidance": {"mandatory": ["[L2 ✗] L2 summary overdue (6 turns): l2_summary=y"], "optional": []},
                    "next_step": "close duty l2: l2_summary=y",
                    "summary_due": {"l2": "write", "l2_pending": 10, "l2_source_event_ids": "a,b"},
                    "duties": [],
                },
                {"state": {"miss": {"l2": 4}, "turn": 2}, "user": "u", "session": "s", "message": "status"},
            )
        finally:
            duty_now.reset_request(tok)
        self.assertEqual(closed["duty_result"]["status"], "ACCEPTED")
        self.assertNotIn("[L2 ✗]", closed["seal"])
        self.assertNotIn("[L2 ✗]", " ".join(closed.get("guidance", {}).get("mandatory") or []))

    def test_event_time_uses_the_account_zone(self):
        shown = format_event_time("", "2026-12-27 21:25:00")
        self.assertTrue(shown.startswith("2026-12-28 00:25:00"), shown)
        self.assertEqual(_event_time("", "2026-12-27 21:25:00"), shown)
        self.assertEqual(format_event_time("", "not-a-date"), "not-a-date")
        src = (SRC / "app" / "server_time.py").read_text(encoding="utf-8")
        self.assertNotIn("+3", src)
        self.assertNotIn("hours=3", src)
        from unittest import mock
        with mock.patch("app.profile.stored_tz", return_value="UTC"):
            utc = format_event_time("acct", "2026-12-27 21:25:00")
        self.assertTrue(utc.startswith("2026-12-27 21:25:00"), utc)

    def test_turn_memory_hits_keep_parent_and_sentences_whole(self):
        parent = "L2 27.12 " + ("сниппеты блока. " * 80)
        self.assertGreater(len(parent), 1000)
        mem, _, alias = memory_merge.build_memory(
            facts=[{"event_id": "ch::remember_1798411040404702539", "time": "2026-12-27", "score": 0.8, "fact": parent}],
            query="сниппеты",
        )
        line = mem["hits"][0]
        self.assertIn("remember_1798411040404702539", line)
        self.assertTrue(line.endswith(parent.strip()[-20:]))
        self.assertNotIn("…", line)
        self.assertNotIn("[cut]", line)
        self.assertNotIn("...", line)
        self.assertEqual(alias[0]["fact"], parent.strip())
        sentences = "Alpha one stays here. Beta two is quiet. The proxy token lives in this center sentence."
        mem2, _, _ = memory_merge.build_memory(
            facts=[{"event_id": "ch::ev_raw", "time": "2026-12-27", "score": 0.4, "fact": sentences}],
        )
        self.assertTrue(mem2["hits"][0].endswith(sentences))
        budgeted, _, _ = memory_merge.build_memory(
            facts=[{"event_id": "ch::ev_raw", "time": "2026-12-27", "score": 0.4, "fact": parent}],
            line_chars=130,
        )
        self.assertLessEqual(len(budgeted["hits"][0]), 130)
        self.assertTrue(budgeted["hits"][0].endswith("…"))

    def test_long_turn_query_can_still_match_a_cube(self):
        pool = [
            {
                "cube_id": "cube_df289d7bc5f5",
                "kind": "moment",
                "status": "community",
                "topic": "t_hypothesis_compton_proton_structure",
                "essence": "Протон состоит из частиц.",
                "content": "proton",
                "score": 1,
            },
            {
                "cube_id": "cube_e1fea799c21d",
                "kind": "lifehack",
                "status": "community",
                "topic": "align proxy upstream idle below the app keep-alive",
                "essence": "Intermittent hangs on reused connections happen when the app closes idle keep-alive sockets before the proxy reuses them.",
                "content": "Set upstream keepalive timeout lower than app server keep-alive timeout.",
                "score": 4,
            },
        ]
        filler = " ".join("alpha%d" % i for i in range(40))
        hits = filter_turn_cubes(pool, "proxy upstream keep-alive idle hangs " + filler)
        self.assertEqual([h["cube_id"] for h in hits], ["cube_e1fea799c21d"])
        self.assertEqual(
            filter_turn_cubes(pool, "how to configure stripe webhook signature verification"),
            [],
        )


if __name__ == "__main__":
    unittest.main()
