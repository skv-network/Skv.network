"""Tests for passive search-statistics observer (src/app/search_stats.py) and export script."""
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))
if os.path.join(ROOT, "scripts") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "scripts"))

from app import passage_rr, search_pack, search_stats as SS, search_text, turn_context as TC
import search_stats_export as SSE


class TestSearchStatsObserver(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db = os.path.join(self._tmp.name, "search_stats.db")
        self._old_env = {
            k: os.environ.get(k)
            for k in (
                "SKV_SEARCH_STATS",
                "SKV_SEARCH_STATS_DB",
                "SKV_SEARCH_STATS_MAX_TURNS",
                "SKV_SEARCH_STATS_TOP_K",
            )
        }
        os.environ["SKV_SEARCH_STATS"] = "1"
        os.environ["SKV_SEARCH_STATS_DB"] = self._db
        SS.reset_turn()

    def tearDown(self):
        SS.reset_turn()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_ranking_identical_with_observer_on_and_off(self):
        """Ranking outputs of turn_context.rank, rerank_recency, and derank_quotes are identical on vs off."""
        now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
        hits = [
            {
                "event_id": f"u1::ev_{i}",
                "time": f"2027-01-01 10:{i:02d}:00",
                "score": round(1.0 - i * 0.02, 5),
                "summary": f"Deployment pipeline discussion item {i} about postgres backup",
                "source": "personal",
            }
            for i in range(1, 36)
        ]
        hits[3]["summary"] = ">>> CRITICAL: postgres backup encryption key rotation policy"
        hits[3]["source"] = "critical"

        # Observer OFF
        os.environ["SKV_SEARCH_STATS"] = "0"
        ranked_off = TC.rank(list(hits), "postgres backup deployment", set(), False, limit=10)
        rec_off = TC.rerank_recency(list(ranked_off), "postgres backup", half_life=36.0, now=now)
        dq_off = search_pack.derank_quotes(list(hits))

        # Observer ON
        os.environ["SKV_SEARCH_STATS"] = "1"
        SS.begin_turn(agent_id="agent_a", session="s1", msg_ref="m1", user_message="postgres backup deployment")
        ranked_on = TC.rank(list(hits), "postgres backup deployment", set(), False, limit=10)
        rec_on = TC.rerank_recency(list(ranked_on), "postgres backup", half_life=36.0, now=now)
        dq_on = search_pack.derank_quotes(list(hits))
        SS.reset_turn()

        self.assertEqual(ranked_off, ranked_on)
        self.assertEqual(rec_off, rec_on)
        self.assertEqual(dq_off, dq_on)

    def test_turn1_top30_components_and_turn2_used_ids_mapping(self):
        """Captures top-30 candidates across staging + tc.rank + shown, then maps m1..mN on turn 2."""
        obs_id = SS.begin_turn(
            agent_id="grok_1",
            session="sess_42",
            msg_ref="ref_100",
            user_message="How did we configure postgres backup?",
            search_as=["postgres backup config"],
            query="postgres backup config",
        )
        self.assertTrue(obs_id)

        # Simulate /api/v7/search staging (40 candidates computed, top 30 kept)
        tok = SS.begin_search(obs_id)
        sem = [(f"u1::ev_{i}", round(0.92 - i * 0.01, 4)) for i in range(1, 41)]
        words = [(f"u1::ev_{i}", round(12.0 - i * 0.2, 4)) for i in range(1, 36)]
        fused = [(f"u1::ev_{i}", round(0.05 - i * 0.001, 6)) for i in range(1, 41)]
        SS.note_hybrid(sem, words, rare=1, w_vec=1.0, w_fts=1.0, fused=fused, pre_impute=fused)
        SS.note_blend([
            (f"u1::ev_{i}", 0.05 - i * 0.001, 0.8, 12.0 + i, 0.9, round(0.04 - i * 0.0008, 6))
            for i in range(1, 41)
        ])
        SS.note_passage_rr([
            (f"u1::ev_{i}", i - 1, 0.75, round(0.35 - i * 0.005, 6))
            for i in range(1, 21)
        ])
        SS.note_quote_derank({"u1::ev_5": "u1::ev_2"})
        self.assertTrue(SS.flush_search(tok))

        # Simulate turn_context.rank in-process on top 12
        rank_entries = [
            {
                "event_id": f"u1::ev_{i}",
                "layer": "critical" if i == 1 else "event",
                "layer_bonus": 0.25 if i == 1 else None,
                "star_pin": (i == 1),
                "utility_factor": 1.12 if i == 2 else None,
                "rank_key": round(1.0 - i * 0.03, 5),
                "score": round(0.04 - i * 0.0008, 6),
                "source": "critical" if i == 1 else "personal",
            }
            for i in range(1, 13)
        ]
        SS.note_turn_rank(rank_entries)

        # Agent receives only 5 shown facts (m1..m5)
        resp = {
            "facts": [
                {"ev": f"u1::ev_{i}", "text": f"fact {i}"}
                for i in range(1, 6)
            ]
        }
        self.assertTrue(SS.finalize_turn1(resp=resp))

        # Turn 2: agent marks m1 and +m4 as used, -m2 as not useful, !m3 as wrong
        self.assertTrue(
            SS.record_turn2(
                session="sess_42",
                agent_id="grok_1",
                msg_ref="ref_100-end",
                used_ids=["m1", "-m2", "!m3", "+m4"],
            )
        )

        # Verify via export query
        records = SSE.query_turns(self._db, since="2020-01-01")
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["agent_id"], "grok_1")
        self.assertEqual(rec["session"], "sess_42")
        self.assertEqual(rec["msg_ref"], "ref_100")
        self.assertEqual(rec["query"], "postgres backup config")
        self.assertEqual(rec["search_as"], "postgres backup config")
        self.assertEqual(len(rec["candidates"]), 30)
        self.assertEqual(rec["shown_count"], 5)
        self.assertEqual(rec["useful_count"], 2)
        self.assertEqual(rec["used_event_ids"], ["u1::ev_1", "u1::ev_4"])

        c1 = rec["candidates"][0]
        self.assertEqual(c1["rank"], 1)
        self.assertEqual(c1["event_id"], "u1::ev_1")
        self.assertEqual(c1["short_id"], "m1")
        self.assertTrue(c1["shown"])
        self.assertTrue(c1["useful"])
        self.assertIn("sem_cos", c1["components"])
        self.assertIn("fts_bm25", c1["components"])
        self.assertIn("rrf_score", c1["components"])
        self.assertIn("recency_factor", c1["components"])
        self.assertIn("passage_rr_score", c1["components"])
        self.assertTrue(c1["components"].get("star_pin"))
        self.assertEqual(c1["components"].get("layer_bonus"), 0.25)

        c2 = rec["candidates"][1]
        self.assertEqual(c2["components"].get("utility_factor"), 1.12)
        self.assertTrue(c2["shown"])
        self.assertFalse(c2["useful"])

        c25 = rec["candidates"][24]
        self.assertEqual(c25["rank"], 25)
        self.assertFalse(c25["shown"])
        self.assertFalse(c25["useful"])
        self.assertIsNone(c25["short_id"])

        # Verify CSV and JSONL export formats
        buf_jsonl = io.StringIO()
        SSE.export_records(records, "jsonl", buf_jsonl)
        parsed = json.loads(buf_jsonl.getvalue().strip())
        self.assertEqual(parsed["obs_id"], obs_id)

        buf_csv = io.StringIO()
        SSE.export_records(records, "csv", buf_csv)
        csv_lines = buf_csv.getvalue().strip().splitlines()
        self.assertEqual(len(csv_lines), 31)  # header + 30 candidates
        self.assertIn("comp_sem_cos", csv_lines[0])
        self.assertIn("comp_fts_bm25", csv_lines[0])

    def test_disabled_observer_writes_nothing(self):
        os.environ["SKV_SEARCH_STATS"] = "0"
        self.assertEqual(SS.begin_turn(agent_id="a", session="s", msg_ref="r"), "")
        self.assertFalse(SS.finalize_turn1(shown_items=[{"ev": "e1"}]))
        self.assertFalse(SS.record_turn2(session="s", msg_ref="r", used_ids="m1"))
        self.assertFalse(os.path.exists(self._db))

    def test_rotation_prunes_oldest_rows(self):
        os.environ["SKV_SEARCH_STATS_MAX_TURNS"] = "100"
        SS._write_counter = SS.PRUNE_EVERY - 1
        conn = SS._open_db(self._db)
        now = time.time()
        for i in range(110):
            conn.execute(
                "INSERT INTO search_turns(obs_id, ts, ts_iso, candidates_json) VALUES (?, ?, ?, ?)",
                (f"old_{i}", now - 1000 + i, "2027-01-01T00:00:00Z", "[]"),
            )
        conn.commit()
        SS._maybe_prune(conn, self._db)
        cnt = conn.execute("SELECT COUNT(*) FROM search_turns").fetchone()[0]
        conn.close()
        self.assertLessEqual(cnt, 100)


if __name__ == "__main__":
    unittest.main()
