"""Addendum 0116: shown window of 10, compaction restarts caches, one heavy item."""
import os
import tempfile
import unittest

from app import shown_recent
from app import turn_layer as L


class ShownWindow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = os.environ.get("SKV_SHOWN_RECENT_DB")
        os.environ["SKV_SHOWN_RECENT_DB"] = os.path.join(self.tmp.name, "shown.db")

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SKV_SHOWN_RECENT_DB", None)
        else:
            os.environ["SKV_SHOWN_RECENT_DB"] = self._old
        shown_recent.end_step()
        self.tmp.cleanup()

    def test_ten_step_window_and_clear(self):
        self.assertEqual(shown_recent.STEPS, 10)
        for i in range(1, 11):
            shown_recent.begin_step()
            shown_recent.filter_shown(
                [{"event_id": "ch::e%d" % i, "summary": "e%d" % i}],
                agent="ag", chain="c",
            )
        shown_recent.begin_step()
        kept = shown_recent.filter_shown(
            [{"event_id": "ch::e1", "summary": "e1"}, {"event_id": "ch::e10", "summary": "e10"}],
            agent="ag", chain="c",
        )
        self.assertEqual([h["event_id"] for h in kept], [])
        self.assertGreater(shown_recent.clear("ag", "c"), 0)
        shown_recent.begin_step()
        again = shown_recent.filter_shown(
            [{"event_id": "ch::e1", "summary": "e1"}],
            agent="ag", chain="c",
        )
        self.assertEqual([h["event_id"] for h in again], ["ch::e1"])


class CadenceRestart(unittest.TestCase):
    def test_restart_is_cycle_zero_and_schedule_is_8_9_10(self):
        restart = L.cadence_slot(12, base_turn=12, restart=True)
        self.assertEqual(restart["cycle_turn"], 0)
        self.assertFalse(restart["profile"] or restart["board"] or restart["project"])
        # The next counted turn is cycle 1. Profile, board, project are 8, 9, 10.
        self.assertEqual(L.cadence_slot(13, base_turn=12)["cycle_turn"], 1)
        self.assertTrue(L.cadence_slot(20, base_turn=12)["profile"])
        self.assertEqual(L.cadence_slot(20, base_turn=12)["cycle_turn"], 8)
        self.assertTrue(L.cadence_slot(21, base_turn=12)["board"])
        self.assertEqual(L.cadence_slot(21, base_turn=12)["cycle_turn"], 9)
        self.assertTrue(L.cadence_slot(22, base_turn=12)["project"])
        self.assertEqual(L.cadence_slot(22, base_turn=12)["cycle_turn"], 10)
        first = L.cadence_slot(1, base_turn=1, step_one=True)
        self.assertTrue(first["profile"] and first["board"] and first["project"])


class OneHeavy(unittest.TestCase):
    def test_recovery_queues_l1_and_l2(self):
        resp = {
            "step_one": True,
            "compaction_restart": True,
            "step_one_context": {"profile": ["p"]},
            "l1_material": {"turns": [1]},
            "l2_material": {"l1_summaries": ["s"]},
        }
        queued = L.keep_one_heavy(resp)
        self.assertEqual(queued, ["l1", "l2"])
        self.assertIn("step_one_context", resp)
        self.assertNotIn("l1_material", resp)
        self.assertNotIn("l2_material", resp)

    def test_l1_queues_l2(self):
        resp = {"l1_material": {"turns": [1]}, "l2_material": {"l1_summaries": ["s"]}}
        queued = L.keep_one_heavy(resp)
        self.assertEqual(queued, ["l2"])
        self.assertIn("l1_material", resp)
        self.assertNotIn("l2_material", resp)

    def test_first_session_bundle_stays(self):
        resp = {
            "step_one": True,
            "step_one_context": {"profile": ["p"]},
            "l1_material": {"turns": [1]},
            "profile_full": True,
        }
        self.assertEqual(L.keep_one_heavy(resp), [])
        self.assertIn("l1_material", resp)
        self.assertTrue(resp.get("profile_full"))
