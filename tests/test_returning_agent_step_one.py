"""Tests for returning-agent long-absence step-one rule in multi-agent lines."""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))

from app import turn_layer as L
from app.turn_pack import core as TP


def _ts(y, m, d, H=0, M=0, S=0):
    return datetime(y, m, d, H, M, S, tzinfo=timezone.utc).timestamp()


def _ts_str(epoch):
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class TestReturningAgentStepOne(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._events_db = os.path.join(self._tmp.name, "events.db")
        self._pack_db = os.path.join(self._tmp.name, "pack.db")
        conn = sqlite3.connect(self._events_db)
        conn.execute(
            "CREATE TABLE event_metadata ("
            "event_id TEXT, time_str TEXT, actor_agent_id TEXT, chain_id TEXT, "
            "essence TEXT, raw_dialogue TEXT, kind TEXT)"
        )
        conn.execute(
            "CREATE TABLE summary_l1 ("
            "session_id TEXT, topic TEXT, summary_text TEXT, summary_json TEXT, "
            "from_rowid INTEGER, to_rowid INTEGER, created_at TEXT, chain_id TEXT)"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def _add_event(self, eid, epoch, actor="other_agent", chain_id="session", text="did work"):
        conn = sqlite3.connect(self._events_db)
        conn.execute(
            "INSERT INTO event_metadata VALUES (?, ?, ?, ?, ?, ?, 'turn')",
            (eid, _ts_str(epoch), actor, chain_id, text, f"Q: hi\nA: {text}"),
        )
        conn.commit()
        conn.close()

    def _add_l1(self, sid, epoch, chain_id="session", text="L1 summary"):
        conn = sqlite3.connect(self._events_db)
        conn.execute(
            "INSERT INTO summary_l1 VALUES (?, 'topic', ?, NULL, 1, 5, ?, ?)",
            (sid, text, _ts_str(epoch), chain_id),
        )
        conn.commit()
        conn.close()

    def test_named_constants(self):
        self.assertEqual(L.LONG_ABSENCE_DAYS, 3)
        self.assertGreaterEqual(L.LONG_ABSENCE_GAP_SEC, 3 * 86400)
        self.assertEqual(L.LONG_ABSENCE_MIN_NEW_L1, 2)

    def test_small_gap_gets_idle_delta_not_step_one(self):
        """Small gap (14h, 4 events from other agent, 0 new L1) -> short idle_delta only, no step_one."""
        t0 = _ts(2027, 1, 1, 10, 0)
        t_ret = t0 + 14 * 3600  # 14 hours later (< 3 days, >= 12h idle delta)

        # Turn 1 (first visit): seeds session state
        r1 = TP.finish(
            {"facts": []},
            {
                "user": "u1",
                "session": "agent_a_sess",
                "actor": "agent_a",
                "chain": "session",
                "db": self._pack_db,
                "events_db": self._events_db,
                "now": t0,
                "message": "start",
            },
        )
        self.assertTrue(r1.get("step_one"))

        # Another agent creates 4 events while agent_a is away (no new L1)
        for i in range(1, 5):
            self._add_event(f"u1::ev_{i}", t0 + i * 3600, actor="agent_b", text=f"work {i}")

        st_before, _ = TP._load_sess(self._pack_db, "u1", "agent_a_sess")
        base_before = int(st_before.get("layer_base") or 0)

        # Returning turn after 14h
        r2 = TP.finish(
            {"facts": [], "l1_pending": 4, "l2_pending": 2},
            {
                "user": "u1",
                "session": "agent_a_sess",
                "actor": "agent_a",
                "chain": "session",
                "db": self._pack_db,
                "events_db": self._events_db,
                "now": t_ret,
                "message": "back",
            },
        )
        self.assertFalse(r2.get("step_one"))
        self.assertIsNone(r2.get("step_one_context"))
        self.assertIsInstance(r2.get("idle_delta"), dict)
        self.assertEqual(len(r2["idle_delta"].get("events") or []), 4)

        st_after, _ = TP._load_sess(self._pack_db, "u1", "agent_a_sess")
        self.assertEqual(int(st_after.get("layer_base") or 0), base_before)

    def test_long_absence_three_days_triggers_step_one_and_restarts_layer_cycle(self):
        """3+ days absence -> full step_one pack, restarts layer_base, preserves L1/L2 counters."""
        t0 = _ts(2027, 1, 1, 10, 0)
        t_ret = t0 + 3 * 86400 + 60  # 3 days + 1 min

        TP.finish(
            {"facts": []},
            {
                "user": "u1",
                "session": "agent_a_sess",
                "actor": "agent_a",
                "chain": "session",
                "db": self._pack_db,
                "events_db": self._events_db,
                "now": t0,
                "message": "start",
            },
        )
        self._add_event("u1::ev_1", t0 + 3600, actor="agent_b", text="something happened")

        r2 = TP.finish(
            {"facts": [], "l1_pending": 7, "l2_pending": 3},
            {
                "user": "u1",
                "session": "agent_a_sess",
                "actor": "agent_a",
                "chain": "session",
                "db": self._pack_db,
                "events_db": self._events_db,
                "now": t_ret,
                "message": "back after 3 days",
            },
        )
        self.assertTrue(r2.get("step_one"))
        self.assertIsInstance(r2.get("step_one_context"), dict)
        self.assertIsNone(r2.get("idle_delta"))

        # Layer cycle restarted to current turn_no (2), NOT step_zero
        st_after, _ = TP._load_sess(self._pack_db, "u1", "agent_a_sess")
        self.assertEqual(int(st_after.get("layer_base") or 0), int(st_after.get("turn") or 0))
        self.assertEqual(int(st_after.get("turn") or 0), 2)

        # L1/L2 counters were NOT reset (summary_l1 table untouched)
        conn = sqlite3.connect(self._events_db)
        l1_cnt = conn.execute("SELECT COUNT(*) FROM summary_l1").fetchone()[0]
        conn.close()
        self.assertEqual(l1_cnt, 0)

    def test_long_absence_two_new_l1_summaries_triggers_step_one_even_under_3_days(self):
        """Even after only 4 hours, 2+ new L1 summaries on the same line trigger full step_one."""
        t0 = _ts(2027, 1, 1, 10, 0)
        t_ret = t0 + 4 * 3600  # only 4 hours

        TP.finish(
            {"facts": []},
            {
                "user": "u1",
                "session": "agent_a_sess",
                "actor": "agent_a",
                "chain": "line_alpha",
                "db": self._pack_db,
                "events_db": self._events_db,
                "now": t0,
                "message": "start",
            },
        )

        # 2 new L1 summaries on ANOTHER chain should NOT trigger for line_alpha
        self._add_l1("l1_other_1", t0 + 1800, chain_id="line_beta")
        self._add_l1("l1_other_2", t0 + 3600, chain_id="line_beta")
        due_other, _ = L.long_absence_due(
            t0, user="u1", chain_id="line_alpha", events_db=self._events_db,
            first=False, existed=True, now=t_ret,
        )
        self.assertFalse(due_other)

        # 1 new L1 summary on line_alpha is still below threshold (2)
        self._add_l1("l1_a_1", t0 + 5400, chain_id="line_alpha")
        due_one, _ = L.long_absence_due(
            t0, user="u1", chain_id="line_alpha", events_db=self._events_db,
            first=False, existed=True, now=t_ret,
        )
        self.assertFalse(due_one)

        # 2nd new L1 summary on line_alpha -> triggers full step_one
        self._add_l1("l1_a_2", t0 + 7200, chain_id="line_alpha")
        due_two, reason = L.long_absence_due(
            t0, user="u1", chain_id="line_alpha", events_db=self._events_db,
            first=False, existed=True, now=t_ret,
        )
        self.assertTrue(due_two)
        self.assertEqual(reason, "l1_summaries")

        r2 = TP.finish(
            {"facts": []},
            {
                "user": "u1",
                "session": "agent_a_sess",
                "actor": "agent_a",
                "chain": "line_alpha",
                "db": self._pack_db,
                "events_db": self._events_db,
                "now": t_ret,
                "message": "back after 2 L1s",
            },
        )
        self.assertTrue(r2.get("step_one"))
        self.assertIsInstance(r2.get("step_one_context"), dict)
        sess_key = TP._chain_sess("u1", "agent_a_sess", "line_alpha")
        st_after, _ = TP._load_sess(self._pack_db, "u1", sess_key)
        self.assertEqual(int(st_after.get("layer_base") or 0), 2)


if __name__ == "__main__":
    unittest.main()
